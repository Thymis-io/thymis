import dataclasses
import json
import logging
import re
from enum import IntEnum
from typing import Annotated, Any, List, Literal, Optional, Union

from pydantic import BaseModel, Discriminator, Tag

logger = logging.getLogger(__name__)


# 7-bit C1 ANSI sequences, https://stackoverflow.com/a/14693789
ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


# See https://github.com/NixOS/nix/blob/68ba6ff4709d936c1a714de35da08f8ed354c710/src/libutil/logging.hh#L11
class ActivityType(IntEnum):
    UNKNOWN = 0
    COPY_PATH = 100
    FILE_TRANSFER = 101
    REALISE = 102
    COPY_PATHS = 103
    BUILDS = 104
    BUILD = 105
    OPTIMISE_STORE = 106
    VERIFY_PATHS = 107
    SUBSTITUTE = 108
    QUERY_PATH_INFO = 109
    POST_BUILD_HOOK = 110
    BUILD_WAITING = 111
    FETCH_TREE = 112


class ResultType(IntEnum):
    FILE_LINKED = 100
    BUILD_LOG_LINE = 101
    UNTRUSTED_PATH = 102
    CORRUPTED_PATH = 103
    SET_PHASE = 104
    PROGRESS = 105
    SET_EXPECTED = 106
    POST_BUILD_LOG_LINE = 107
    FETCH_STATUS = 108


def get_nix_line_discriminator(v: Any):
    if isinstance(v, dict):
        if "action" in v:
            if v["action"] == "msg":
                # discriminate between MessageNixLine and ErrorInfoNixLine
                # using "raw_msg"
                if "raw_msg" in v:
                    return "msg_ei"
                return "msg"
            # action is "start", "stop", or "result"
            return v["action"]
    action = getattr(v, "action", None)
    if action == "msg":
        if hasattr(v, "raw_msg"):
            return "msg_ei"
        return "msg"
    return action


# Closely follows  https://github.com/NixOS/nix/blob/11452ce674918084be9aac1d92e1481177f78e0c/src/libmain/progress-bar.cc
class MessageNixLine(BaseModel):
    action: Literal["msg"]
    level: int
    msg: str


class TraceNixLine(BaseModel):
    raw_msg: str


class ErrorInfoNixLine(BaseModel):
    action: Literal["msg"]
    level: int
    msg: str
    raw_msg: str
    line: Optional[int] = None
    column: Optional[int] = None
    file: Optional[str] = None
    trace: Optional[List[TraceNixLine]] = None


class StartActivityNixLine(BaseModel):
    action: Literal["start"]
    id: int
    level: int
    type: int
    text: str
    parent: int
    fields: Optional[List[Union[int, str]]] = None


class StopActivityNixLine(BaseModel):
    action: Literal["stop"]
    id: int


class ResultNixLine(BaseModel):
    action: Literal["result"]
    id: int
    type: int
    fields: Optional[List[Union[int, str]]] = None


class ParsedNixLineModel(BaseModel):
    nix_line: Annotated[
        Union[
            Annotated[MessageNixLine, Tag("msg")],
            Annotated[ErrorInfoNixLine, Tag("msg_ei")],
            Annotated[StartActivityNixLine, Tag("start")],
            Annotated[StopActivityNixLine, Tag("stop")],
            Annotated[ResultNixLine, Tag("result")],
        ],
        Discriminator(get_nix_line_discriminator),
    ]


class NixTransferStatus(BaseModel):
    done: int
    expected: int
    running: int
    failed: int


# Directions a transfer can go: into the local store ("download") and out to a
# remote store, i.e. the target device ("upload"). "other" collects transfers
# nix does not label.
TRANSFER_DIRECTIONS = ("download", "upload", "other")


class NixTransferSummary(BaseModel):
    download: Optional[NixTransferStatus] = None
    upload: Optional[NixTransferStatus] = None
    other: Optional[NixTransferStatus] = None


class NixActivityStatus(BaseModel):
    """Progress of one kind of nix activity (builds, realise, copy paths).

    The flat ``done``/``expected`` counters on ``ParsedNixProcess`` sum these
    across units that are not comparable (derivations, paths). Keeping the
    per-kind numbers lets the progress estimator weight what is actually
    being worked on.
    """

    type: int
    done: int
    expected: int
    running: int
    failed: int


class ParsedNixProcess(BaseModel):
    done: int
    expected: int
    running: int
    failed: int
    transfer: NixTransferSummary
    activities: dict[str, NixActivityStatus] = {}
    errors: list[ErrorInfoNixLine] = []
    logs_by_level: dict[int, list[str]] = {}


def parse_nix_line(line: bytes) -> ParsedNixLineModel:
    line = line[len(b"@nix ") :]
    parsed = json.loads(line)
    parsed_obj = ParsedNixLineModel.model_validate({"nix_line": parsed})
    if hasattr(parsed_obj.nix_line, "msg") and type(parsed_obj.nix_line.msg) == str:
        parsed_obj.nix_line.msg = ansi_escape.sub("", parsed_obj.nix_line.msg)
    return parsed_obj


async def log_exceptions(awaitable):
    try:
        return await awaitable
    except Exception:
        import sys

        exc_info = sys.exc_info()
        logger.exception("Unhandled exception", exc_info=exc_info)


@dataclasses.dataclass
class NixActivityResult:
    type: int
    fields: List[Union[int, str]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class ActivitiesDoneExpectedFailed:
    activity_info_by_id: dict[int, "ActivityInfo"] = dataclasses.field(
        default_factory=dict
    )
    done: int = 0
    expected: int = 0
    failed: int = 0


# Store URIs that name the store on this machine. nix logs the default
# daemon-backed store as plain "daemon" and a chroot store as "local://...":
# neither is a remote store, so bytes moving between them and a cache or a
# device are not uploads just because the URI is not literally "local://".
_LOCAL_STORE_URIS = frozenset({"daemon", "local"})


def _is_local_store(store_uri: str) -> bool:
    return store_uri in _LOCAL_STORE_URIS or store_uri.startswith("local://")


def transfer_direction_of(start: StartActivityNixLine) -> Optional[str]:
    """Which way the bytes of a transfer activity move.

    nix describes a store path copy as [path, from, to] store URIs, and a raw
    file download as [url] with a "downloading"/"uploading" text.
    """
    if start.type == ActivityType.COPY_PATH:
        fields = start.fields or []
        if len(fields) < 3:
            return "other"
        from_store, to_store = str(fields[1]), str(fields[2])
        if not _is_local_store(to_store):
            return "upload"
        if not _is_local_store(from_store):
            return "download"
        return "other"
    if start.type == ActivityType.FILE_TRANSFER:
        text = start.text.lower()
        if text.startswith("downloading"):
            return "download"
        if text.startswith("uploading"):
            return "upload"
        return "other"
    return None


@dataclasses.dataclass
class TransferTotals:
    done: int = 0
    expected: int = 0
    failed: int = 0
    running: int = 0


@dataclasses.dataclass
class ActivityInfo:
    type: int
    done: int = 0
    expected: int = 0
    running: int = 0
    failed: int = 0
    phase: Optional[str] = None
    expected_by_type: dict[int, int] = dataclasses.field(default_factory=dict)
    last_line: Optional[str] = None
    transfer_direction: Optional[str] = None


class NixParser:
    def __init__(self):
        self.activity_info_by_id: dict[int, ActivityInfo] = {}
        self.activities_done_expect_failed_by_type: dict[
            int, ActivitiesDoneExpectedFailed
        ] = {}
        self.error_logs = []  # level 0
        self.warnings = []  # level 1
        self.notices = []  # level 2
        self.infos = []  # level 3
        self.other_messages = []  # level 4 and above

        self.errors = []

        self.files_linked = 0
        self.bytes_linked = 0
        self.corrupted_paths = 0
        self.untrusted_paths = 0

        # type -> direction -> bytes of transfer activities that have stopped
        self.finished_transfer_totals: dict[int, dict[str, TransferTotals]] = {}

        self.msg_output = ""

    def get_log_by_level(self, level):
        if level < 4:
            return {
                0: self.error_logs,
                1: self.warnings,
                2: self.notices,
                3: self.infos,
            }[level]
        return self.other_messages

    @classmethod
    def take_complete_lines(cls, buffer: bytearray):
        output = bytearray()
        last_newline = buffer.rfind(b"\n")
        if last_newline == -1:
            return output
        output[:] = buffer[: last_newline + 1].copy()
        buffer[:] = buffer[last_newline + 1 :]
        return output

    def process_buffer(self, buffer: bytearray):
        normal_stderr = bytearray()
        has_handled_nix_lines = False
        lines = buffer.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.startswith(b"@nix "):
                # Check if line ends with newline, otherwise it's incomplete
                if not line.endswith(b"\n"):
                    # Keep incomplete @nix line in buffer for next iteration
                    normal_stderr += line
                    continue
                try:
                    parsed = self.handle_line(line)
                    if hasattr(parsed.nix_line, "msg") and parsed.nix_line.msg:
                        self.msg_output += str(parsed.nix_line.msg) + "\n"
                except (json.JSONDecodeError, Exception) as e:
                    logger.warning(
                        "Failed to parse @nix line (len=%d): %s",
                        len(line),
                        e,
                    )
                    # Treat as normal stderr
                    normal_stderr += line
                    self.msg_output += line.decode("utf-8", errors="replace")
                    continue
                has_handled_nix_lines = True
            else:
                normal_stderr += line
                self.msg_output += line.decode("utf-8", errors="replace")
        buffer[:] = normal_stderr
        return has_handled_nix_lines

    def handle_line(self, line):
        # expect: line is "@nix {jsonjson}"
        if not line.startswith(b"@nix "):
            raise ValueError(f"Unexpected line: {line}")
        parsed = parse_nix_line(line)
        # logger.info("Parsed lineA: %s", parsed)

        if isinstance(parsed.nix_line, StartActivityNixLine):
            self.activity_info_by_id[parsed.nix_line.id] = ActivityInfo(
                parsed.nix_line.type,
                transfer_direction=transfer_direction_of(parsed.nix_line),
            )
            self.activities_done_expect_failed_by_type.setdefault(
                parsed.nix_line.type, ActivitiesDoneExpectedFailed()
            )
            self.activities_done_expect_failed_by_type[
                parsed.nix_line.type
            ].activity_info_by_id[parsed.nix_line.id] = self.activity_info_by_id[
                parsed.nix_line.id
            ]
            if parsed.nix_line.text:
                if parsed.nix_line.level < 4:
                    self.get_log_by_level(parsed.nix_line.level).append(
                        f"{parsed.nix_line.text}..."
                    )
                else:
                    self.other_messages.append(f"{parsed.nix_line.text}...")
        elif isinstance(parsed.nix_line, StopActivityNixLine):
            activity_info = self.activity_info_by_id[parsed.nix_line.id]
            activity_by_type = self.activities_done_expect_failed_by_type[
                activity_info.type
            ]
            activity_by_type.done += activity_info.done
            activity_by_type.expected += activity_info.expected
            activity_by_type.failed += activity_info.failed

            if activity_info.transfer_direction is not None:
                totals = self.finished_transfer_totals.setdefault(
                    activity_info.type, {}
                ).setdefault(activity_info.transfer_direction, TransferTotals())
                totals.done += activity_info.done
                totals.expected += max(activity_info.expected, activity_info.done)
                totals.failed += activity_info.failed

            for type_, count in activity_info.expected_by_type.items():
                self.activities_done_expect_failed_by_type[type_].expected -= count

            del activity_by_type.activity_info_by_id[parsed.nix_line.id]
            del self.activity_info_by_id[parsed.nix_line.id]
        elif isinstance(parsed.nix_line, ResultNixLine):
            line_type = parsed.nix_line.type
            if line_type == ResultType.FILE_LINKED:
                self.files_linked += 1
                self.bytes_linked += int(parsed.nix_line.fields[0])
                logger.info("Linked %s bytes", parsed.nix_line.fields[0])
                logger.info("Linked %s files", self.files_linked)
            elif (
                line_type == ResultType.BUILD_LOG_LINE
                or line_type == ResultType.POST_BUILD_LOG_LINE
            ):
                last_line = str(parsed.nix_line.fields[0]).rstrip(" \n\r\t")
                activity_info = self.activity_info_by_id[parsed.nix_line.id]
                activity_info.last_line = last_line
            elif line_type == ResultType.UNTRUSTED_PATH:
                self.untrusted_paths += 1
            elif line_type == ResultType.CORRUPTED_PATH:
                self.corrupted_paths += 1
            elif line_type == ResultType.SET_PHASE:
                activity_info = self.activity_info_by_id[parsed.nix_line.id]
                activity_info.phase = parsed.nix_line.fields[0]
            elif line_type == ResultType.PROGRESS:
                activity_info = self.activity_info_by_id[parsed.nix_line.id]
                activity_info.done = parsed.nix_line.fields[0]
                activity_info.expected = parsed.nix_line.fields[1]
                activity_info.running = parsed.nix_line.fields[2]
                activity_info.failed = parsed.nix_line.fields[3]
            elif line_type == ResultType.SET_EXPECTED:
                activity_info = self.activity_info_by_id[parsed.nix_line.id]
                set_for_type = parsed.nix_line.fields[0]
                self.activities_done_expect_failed_by_type.setdefault(
                    set_for_type, ActivitiesDoneExpectedFailed()
                )
                self.activities_done_expect_failed_by_type[
                    set_for_type
                ].expected -= activity_info.expected_by_type.get(set_for_type, 0)
                activity_info.expected_by_type[set_for_type] = int(
                    parsed.nix_line.fields[1]
                )
                self.activities_done_expect_failed_by_type[
                    set_for_type
                ].expected += activity_info.expected_by_type[set_for_type]
            elif line_type == ResultType.FETCH_STATUS:
                last_line = str(parsed.nix_line.fields[0])
                activity_info = self.activity_info_by_id[parsed.nix_line.id]
                activity_info.last_line = last_line
            else:
                logger.info("Unhandled result: %s", parsed)
        elif isinstance(parsed.nix_line, MessageNixLine):
            if parsed.nix_line.level == 0:
                self.error_logs.append(parsed.nix_line.msg)
            elif parsed.nix_line.level == 1:
                self.warnings.append(parsed.nix_line.msg)
            elif parsed.nix_line.level == 2:
                self.notices.append(parsed.nix_line.msg)
            elif parsed.nix_line.level == 3:
                self.infos.append(parsed.nix_line.msg)
            elif parsed.nix_line.level >= 4:
                self.other_messages.append(parsed.nix_line.msg)
        elif isinstance(parsed.nix_line, ErrorInfoNixLine):
            self.errors.append(parsed.nix_line)
        else:
            logger.info("Unhandled line: %s", parsed)

        return parsed

    # Activity types whose PROGRESS results count items (paths, builds, ...).
    # COPY_PATH and FILE_TRANSFER report byte offsets through the very same
    # fields, so letting them into the global counters makes the totals scale
    # with payload size instead of the number of things being copied.
    ITEM_PROGRESS_ACTIVITIES = frozenset(
        {
            ActivityType.COPY_PATHS,
            ActivityType.BUILDS,
            ActivityType.REALISE,
        }
    )

    def calc_activities_done_expected_failed(
        self,
    ) -> tuple[int, int, int, int, dict[str, NixActivityStatus]]:
        global_done = 0
        global_running = 0
        global_expected = 0
        global_failed = 0
        by_type: dict[str, NixActivityStatus] = {}
        for type_, activities in self.activities_done_expect_failed_by_type.items():
            if type_ not in self.ITEM_PROGRESS_ACTIVITIES:
                continue
            done = activities.done
            expected = activities.expected
            running = 0
            failed = activities.failed
            for activity in activities.activity_info_by_id.values():
                done += activity.done
                expected += activity.expected
                running += activity.running
                failed += activity.failed
            global_done += done
            global_running += running
            global_expected += expected
            global_failed += failed
            by_type[ActivityType(type_).name.lower()] = NixActivityStatus(
                type=int(type_),
                done=done,
                expected=expected,
                running=running,
                failed=failed,
            )
        return global_done, global_expected, global_running, global_failed, by_type

    def calc_transfer_status(self) -> NixTransferSummary:
        # nix nests the file downloads (FILE_TRANSFER) that move a store path's
        # bytes inside the COPY_PATH activity for that path, and reports both in
        # bytes. Counting both would double count them, so prefer COPY_PATH and
        # only fall back to bare FILE_TRANSFER activities — HTTP fetches that are
        # not part of a store path copy, e.g. cache metadata — if no copy path
        # was tracked. COPY_PATH covers both directions: downloading a path from
        # a cache and copying a path to another store such as the target device.
        activity_types: tuple[int, ...] = (ActivityType.COPY_PATH,)
        if ActivityType.COPY_PATH not in self.activities_done_expect_failed_by_type:
            activity_types = (ActivityType.FILE_TRANSFER,)

        activities_by_type = [
            self.activities_done_expect_failed_by_type[type_]
            for type_ in activity_types
            if type_ in self.activities_done_expect_failed_by_type
        ]

        totals: dict[str, TransferTotals] = {
            direction: TransferTotals() for direction in TRANSFER_DIRECTIONS
        }

        for type_ in activity_types:
            for direction, finished in self.finished_transfer_totals.get(
                type_, {}
            ).items():
                totals[direction].done += finished.done
                totals[direction].expected += finished.expected
                totals[direction].failed += finished.failed

        for activities in activities_by_type:
            for activity in activities.activity_info_by_id.values():
                if activity.transfer_direction is None:
                    continue
                # nix never fills in the `running` field of transfer progress,
                # so every transfer activity that has not stopped yet is one
                # transfer in flight.
                totals[activity.transfer_direction].done += activity.done
                totals[activity.transfer_direction].expected += max(
                    activity.expected, activity.done
                )
                totals[activity.transfer_direction].running += 1
                totals[activity.transfer_direction].failed += activity.failed

        # A copy batch announces the total number of bytes it is going to
        # transfer via SET_EXPECTED. Using that as the denominator keeps a
        # multi-path copy at one smooth 0-100% instead of restarting at every
        # path boundary. nix does not say which direction the batch moves, but a
        # batch only has one, so it can be attributed once it is known.
        # Read the announcement off the activities that made it: the per-type
        # bucket also accumulates the size of every finished path on stop, which
        # would grow the denominator with each completed path.
        declared = sum(
            activity.expected_by_type.get(type_, 0)
            for activity in self.activity_info_by_id.values()
            for type_ in activity_types
        )
        transferring = [
            d
            for d in TRANSFER_DIRECTIONS
            if totals[d].done > 0 or totals[d].expected > 0 or totals[d].running > 0
        ]
        if len(transferring) == 1:
            direction = transferring[0]
            totals[direction].expected = max(
                totals[direction].expected, declared, totals[direction].done
            )

        return NixTransferSummary(
            **{
                direction: NixTransferStatus(
                    done=totals[direction].done,
                    expected=totals[direction].expected,
                    running=totals[direction].running,
                    failed=totals[direction].failed,
                )
                for direction in TRANSFER_DIRECTIONS
                if totals[direction].done > 0
                or totals[direction].expected > 0
                or totals[direction].running > 0
                or totals[direction].failed > 0
            }
        )

    def get_model(self) -> ParsedNixProcess:
        (
            global_done,
            global_expected,
            global_running,
            global_failed,
            activities,
        ) = self.calc_activities_done_expected_failed()
        transfer = self.calc_transfer_status()

        return ParsedNixProcess(
            done=global_done,
            expected=global_expected,
            running=global_running,
            failed=global_failed,
            transfer=transfer,
            activities=activities,
            errors=self.errors,
            logs_by_level={
                0: self.error_logs,
                1: self.warnings,
                2: self.notices,
                3: self.infos,
                # 4: self.other_messages,
            },
        )
