import { browser } from '$app/env';
import { get, writable } from 'svelte/store';
import { fetchWithNotify } from './fetchWithNotify';

export type TaskState = 'pending' | 'running' | 'completed' | 'failed';

export type NixTransferStatus = {
	done: number;
	expected: number;
	running: number;
	failed: number;
};

/**
 * nix reports transfers per direction: "download" pulls store paths into the
 * controller's store (binary caches), "upload" copies them out to a remote
 * store, i.e. the target device. "other" collects transfers nix does not label.
 */
export type TransferDirection = 'download' | 'upload' | 'other';

export const TRANSFER_DIRECTIONS: TransferDirection[] = ['download', 'upload', 'other'];

export type NixTransferSummary = {
	download?: NixTransferStatus;
	upload?: NixTransferStatus;
	other?: NixTransferStatus;
};

export type TaskTransfer = NixTransferStatus & {
	direction: TransferDirection;
};

export type NixProcessStatus = {
	done: number;
	expected: number;
	running: number;
	failed: number;
	transfer?: NixTransferSummary;
	activities?: Record<string, NixActivityStatus>;
};

export type NixActivityStatus = {
	type: number;
	done: number;
	expected: number;
	running: number;
	failed: number;
};

export type TaskProcess = {
	task_id: string;
	process_index: number;

	started_at?: string;
	ended_at?: string;

	process_program?: string;
	process_args?: string[];
	process_env?: Record<string, string>;
	process_stdout?: string;
	process_stderr?: string;

	nix_status?: NixProcessStatus;
	nix_errors?: {
		msg: string;
		raw_msg: string;
		line?: number;
		column?: number;
		file?: string;
	}[];

	nix_files_linked?: number;
	nix_bytes_linked?: number;
	nix_corrupted_paths?: number;
	nix_untrusted_paths?: number;

	nix_error_logs?: string[];
	nix_warning_logs?: string[];
	nix_notice_logs?: string[];
	nix_info_logs?: string[];
};

export type TaskProgressMeasure = 'counters' | 'transfers' | 'estimated' | 'children' | 'none';

export type TaskProgressStep = {
	key: string;
	weight: number;
	fraction: number;
	state: TaskState;
	measure: TaskProgressMeasure;
	started_at?: string;
	estimate_seconds?: number;
	extrapolate_to?: number;
};

export type TaskProgress = {
	percent: number;
	step_key?: string;
	step_index: number;
	step_count: number;
	steps: TaskProgressStep[];
	eta_seconds?: number | null;
	state: TaskState;
	started_at?: string;
};

export type Task = {
	id: string;
	submitted_time: string;
	start_time?: string;
	end_time?: string;
	state: TaskState;
	exception?: string;
	task_type: string;
	task_submission_data: Record<string, unknown> | null;
	task_submission_data_raw: Record<string, unknown> | null;
	processes: TaskProcess[];
	progress?: TaskProgress | null;

	parent_task_id?: string;
	children?: string[];
};

export type TaskShort = {
	id: string;
	task_type: string;
	state: TaskState;
	submitted_time: string;
	start_time?: string;
	end_time?: string;
	exception?: string;
	task_submission_data: Record<string, unknown>;

	nix_status?: NixProcessStatus;
	progress?: TaskProgress | null;
};

export type TasksShort = Record<string, TaskShort>;

/**
 * Sums the transfer progress of every process of a task, per direction, so a
 * task can show what is being downloaded and what is being copied to the
 * target device without looking into single processes.
 */
export const aggregateTransfers = (processes: TaskProcess[] | undefined): TaskTransfer[] => {
	const totals: Partial<Record<TransferDirection, TaskTransfer>> = {};
	for (const process of processes ?? []) {
		const summary = process.nix_status?.transfer;
		if (!summary) continue;
		for (const direction of TRANSFER_DIRECTIONS) {
			const status = summary[direction];
			if (!status) continue;

			const total = (totals[direction] ??= {
				direction,
				done: 0,
				expected: 0,
				running: 0,
				failed: 0
			});

			total.done += status.done;
			total.expected += status.expected;
			total.running += status.running;
			total.failed += status.failed;
		}
	}
	return TRANSFER_DIRECTIONS.map((direction) => totals[direction]).filter(
		(transfer): transfer is TaskTransfer => !!transfer
	);
};

type ShortTaskMessage = {
	type: 'new_short_task' | 'short_task_update';
	task_id: string;
	task: TaskShort;
};

type SubscripedTaskMessage = { type: 'subscribed_task'; task_id: string; task: Task };
type SubscripedTaskOutputMessage = { type: 'subscribed_task_output'; task_id: string; task: Task };

const mergeProgress = <T extends { state: TaskState; progress?: TaskProgress | null }>(
	previous: T | undefined,
	incoming: T
): T => {
	const prev = previous?.progress;
	const next = incoming.progress;
	if (
		prev &&
		next &&
		(previous?.state === 'running' || prev.state === 'running') &&
		next.state === 'running' &&
		next.percent < prev.percent
	) {
		// Nix can discover more work after a counter-backed step started. Do not
		// make the bar jump backwards; keep the previous estimate until the new
		// one catches up.
		return { ...incoming, progress: prev };
	}
	return incoming;
};

let socket: WebSocket | undefined;

export const taskStatus = writable<Record<string, TaskShort>>({});
export const subscribedTask = writable<Task | null>(null);

// Ticks once a second so time-estimated progress steps keep advancing between
// task updates without inventing motion for counter-backed steps.
export const taskClock = writable(Date.now());

export const getAllTasks = async (
	limit: number,
	offset: number,
	fetch: typeof window.fetch = window.fetch
) => {
	const url = `/api/tasks?limit=${limit}&offset=${offset}`;
	const response = await fetchWithNotify(url, undefined, {}, fetch);
	const totalCount = response.headers.get('total-count');

	return { tasks: (await response.json()) as TaskShort[], totalCount };
};

export const getTask = async (taskId: string, fetch: typeof window.fetch = window.fetch) => {
	const response = await fetchWithNotify(`/api/tasks/${taskId}`, undefined, {}, fetch);
	return (await response.json()) as Task;
};

export const cancelTask = async (taskId: string, fetch: typeof window.fetch = window.fetch) => {
	const response = await fetchWithNotify(
		`/api/tasks/${taskId}/cancel`,
		{ method: 'POST' },
		{},
		fetch
	);
	return response;
};

export const retryTask = async (taskId: string, fetch: typeof window.fetch = window.fetch) => {
	const response = await fetchWithNotify(
		`/api/tasks/${taskId}/retry`,
		{
			method: 'POST'
		},
		{},
		fetch
	);
	return response;
};

let resolvePromise: () => void;
let socketPromise = new Promise<void>((resolve) => {
	resolvePromise = resolve;
});

const isSameProcess = (a: TaskProcess, b: TaskProcess) => {
	return a.task_id === b.task_id && a.process_index === b.process_index;
};

const mergeProcesses = (existingProcesses: TaskProcess[], incomingProcesses: TaskProcess[]) => {
	const results: TaskProcess[] = incomingProcesses.map((incoming) => {
		const existing = existingProcesses.find((p) => isSameProcess(p, incoming));
		return {
			...existing,
			...incoming,
			process_stdout: (existing?.process_stdout ?? '') + (incoming.process_stdout ?? ''),
			process_stderr: (existing?.process_stderr ?? '') + (incoming.process_stderr ?? ''),
			nix_errors: (existing?.nix_errors ?? []).concat(incoming.nix_errors ?? []),
			nix_error_logs: (existing?.nix_error_logs ?? []).concat(incoming.nix_error_logs ?? []),
			nix_warning_logs: (existing?.nix_warning_logs ?? []).concat(incoming.nix_warning_logs ?? []),
			nix_notice_logs: (existing?.nix_notice_logs ?? []).concat(incoming.nix_notice_logs ?? []),
			nix_info_logs: (existing?.nix_info_logs ?? []).concat(incoming.nix_info_logs ?? [])
		};
	});

	for (const existing of existingProcesses) {
		if (!incomingProcesses.some((incoming) => isSameProcess(incoming, existing))) {
			results.push(existing);
		}
	}

	return results;
};

const startSocket = () => {
	console.log('starting task_status socket');
	// get schemed from current location
	const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
	socket = new WebSocket(`${scheme}://${window.location.host}/api/task_status`);
	socket.onopen = () => {
		console.log('task_status socket opened');
		resolvePromise();
	};
	socket.onmessage = async (event) => {
		const data = JSON.parse(event.data) as
			ShortTaskMessage | SubscripedTaskMessage | SubscripedTaskOutputMessage;
		if (data.type === 'new_short_task' || data.type === 'short_task_update') {
			taskStatus.update((ts) => {
				const taskPage = new URL(window.location.href).searchParams.get('task-page') ?? '1';
				if (data.task.id in ts || (data.type === 'new_short_task' && taskPage === '1')) {
					ts[data.task.id] = mergeProgress(ts[data.task.id], data.task);
				}
				return ts;
			});
			subscribedTask.update((task) => {
				if (task && task.id === data.task_id) {
					return mergeProgress(task, { ...task, ...data.task });
				}
				return task;
			});
		} else if (data.type === 'subscribed_task') {
			subscribedTask.set(data.task);
		} else if (data.type === 'subscribed_task_output') {
			subscribedTask.update((task) => {
				if (task && task.id === data.task_id) {
					return mergeProgress(task, {
						...data.task,
						processes: mergeProcesses(task.processes ?? [], data.task.processes ?? [])
					});
				}
				return task;
			});
		}
	};
	socket.onclose = () => {
		console.log('task_status socket closed');
		socketPromise = new Promise<void>((resolve) => {
			resolvePromise = resolve;
		});
		setTimeout(startSocket, 1000);
	};
};

export const subscribeTask = async (taskId: string) => {
	await socketPromise;
	if (!socket || taskId === get(subscribedTask)?.id) return;
	subscribedTask.set(null);
	socket.send(JSON.stringify({ type: 'subscribe_task', task_id: taskId }));
};

if (browser) {
	startSocket();
	setInterval(() => taskClock.set(Date.now()), 1000);
}
