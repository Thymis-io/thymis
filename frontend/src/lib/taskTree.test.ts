import { describe, it, expect } from 'vitest';
import type { TaskShort, TaskState } from './taskstatus';
import {
	VISIBLE_CHILDREN,
	buildTaskTree,
	flattenSubtaskTree,
	flattenTaskTree,
	withLiveDescendants,
	type TaskTreeRow
} from './taskTree';

const task = (
	id: string,
	parent: string | null = null,
	{ state = 'completed', second = 0 }: { state?: TaskState; second?: number } = {}
): TaskShort => ({
	id,
	parent_task_id: parent ?? undefined,
	state,
	task_type: 'build_project_task',
	submitted_time: `2026-01-01T00:00:${String(second).padStart(2, '0')}Z`,
	task_submission_data: {}
});

const describeRows = (rows: TaskTreeRow[]) =>
	rows.map((row) =>
		row.kind === 'task' ? `${row.depth}:${row.task.id}` : `${row.depth}:more(${row.hidden})`
	);

/** Each line as the id of its task, `+` when the line goes on below the row. */
const describeLines = (rows: TaskTreeRow[]) =>
	rows.map((row) => row.lines.map((line) => `${line.parentId}${line.continues ? '+' : ''}`));

const children = (parent: string, count: number) =>
	Array.from({ length: count }, (_, i) => task(`${parent}${i}`, parent, { second: i + 1 }));

const ids = (parent: string, count: number, depth: number) =>
	Array.from({ length: count }, (_, i) => `${depth}:${parent}${i}`);

const state = (expanded: string[] = [], collapsed: string[] = []) => ({
	expanded: new Set(expanded),
	collapsed: new Set(collapsed)
});

const N = VISIBLE_CHILDREN;

describe('flattenTaskTree', () => {
	it('shows the first children without a more row', () => {
		const rows = flattenTaskTree(buildTaskTree([task('p'), ...children('p', N)]), state());

		expect(describeRows(rows)).toEqual(['0:p', ...ids('p', N, 1)]);
	});

	it('hides further children behind a more row', () => {
		const rows = flattenTaskTree(buildTaskTree([task('p'), ...children('p', N + 1)]), state());

		expect(describeRows(rows)).toEqual(['0:p', ...ids('p', N, 1), '1:more(1)']);
	});

	it('shows all children of an expanded parent and offers to show fewer', () => {
		const rows = flattenTaskTree(buildTaskTree([task('p'), ...children('p', N + 1)]), state(['p']));

		expect(describeRows(rows)).toEqual(['0:p', ...ids('p', N + 1, 1), '1:more(1)']);
		expect(rows.at(-1)).toMatchObject({ kind: 'more', parentId: 'p', expanded: true });
	});

	it('applies the limit at each level', () => {
		const tasks = [task('p'), ...children('p', N + 1), ...children('p0', N + 2)];

		const collapsed = describeRows(flattenTaskTree(buildTaskTree(tasks), state(['p'])));
		const expanded = describeRows(flattenTaskTree(buildTaskTree(tasks), state(['p', 'p0'])));

		expect(collapsed).toEqual([
			'0:p',
			'1:p0',
			...ids('p0', N, 2),
			'2:more(2)',
			...ids('p', N + 1, 1).slice(1),
			'1:more(1)'
		]);
		expect(expanded.filter((row) => row.startsWith('2:p0'))).toHaveLength(N + 2);
	});

	it('keeps children in submission order whatever their state', () => {
		const tasks = [
			task('p'),
			task('running', 'p', { state: 'running', second: 4 }),
			task('completed', 'p', { state: 'completed', second: 1 }),
			task('failed', 'p', { state: 'failed', second: 3 }),
			task('pending', 'p', { state: 'pending', second: 2 })
		];

		const rows = flattenTaskTree(buildTaskTree(tasks), state(['p']));

		expect(describeRows(rows).slice(0, 5)).toEqual([
			'0:p',
			'1:completed',
			'1:pending',
			'1:failed',
			'1:running'
		]);
	});

	it('hides all children of a collapsed task, more row included, and still counts them', () => {
		const tasks = [task('p'), ...children('p', N + 1), ...children('p0', 1)];

		const rows = flattenTaskTree(buildTaskTree(tasks), state(['p'], ['p']));

		expect(describeRows(rows)).toEqual(['0:p']);
		expect(rows[0]).toMatchObject({ childCount: N + 1, collapsed: true });
	});

	it('does not count a task without children as collapsed', () => {
		const rows = flattenTaskTree(buildTaskTree([task('p')]), state([], ['p']));

		expect(rows[0]).toMatchObject({ childCount: 0, collapsed: false });
	});

	it("runs each task's line down to its last row: the more row, or else the last child", () => {
		const tasks = [task('p'), ...children('p', N + 1), ...children('p0', 1)];

		const rows = flattenTaskTree(buildTaskTree(tasks), state());

		expect(describeRows(rows)).toEqual([
			'0:p',
			'1:p0',
			'2:p00',
			...ids('p', N, 1).slice(1),
			'1:more(1)'
		]);
		expect(describeLines(rows)).toEqual([
			[],
			['p+'],
			['p+', 'p0'],
			...Array(N - 1).fill(['p+']),
			['p']
		]);
	});
});

describe('buildTaskTree', () => {
	it('makes a task whose parent is not loaded a top-level task, newest first', () => {
		const roots = buildTaskTree([
			task('old', null, { second: 1 }),
			task('orphan', 'missing', { second: 2 })
		]);

		expect(roots.map((root) => root.task.id)).toEqual(['orphan', 'old']);
	});
});

describe('flattenSubtaskTree', () => {
	it("draws a task's children at depth 0, in submission order and limited, with its more row", () => {
		const subtasks = [...children('p', N + 1).reverse(), task('below', 'p0', { second: 59 })];

		const rows = flattenSubtaskTree(task('p', 'grandparent'), subtasks, state());

		expect(describeRows(rows)).toEqual([
			'0:p0',
			'1:below',
			...ids('p', N, 0).slice(1),
			'0:more(1)'
		]);
		expect(rows.at(-1)).toMatchObject({ parentId: 'p' });
	});

	it("leaves out the line to `parent`, which isn't a row", () => {
		const subtasks = [...children('p', 1), task('below', 'p0', { second: 59 })];

		const rows = flattenSubtaskTree(task('p'), subtasks, state());

		expect(describeLines(rows)).toEqual([[], ['p0']]);
	});

	it('keeps `parent` as the root when a cycle leads back to it', () => {
		const rows = flattenSubtaskTree(task('p', 'c'), [task('c', 'p')], state());

		expect(describeRows(rows)).toEqual(['0:c']);
	});
});

describe('withLiveDescendants', () => {
	it('overlays live versions and adds live tasks below loaded or anchor tasks', () => {
		const loaded = [task('root'), task('child', 'root')];
		const live = {
			child: task('child', 'root', { state: 'running' }),
			grandchild: task('grandchild', 'child'),
			underAnchor: task('underAnchor', 'anchor'),
			unrelated: task('unrelated')
		};

		const tasks = withLiveDescendants(loaded, live, ['anchor']);

		expect(tasks.map((t) => t.id).sort()).toEqual(['child', 'grandchild', 'root', 'underAnchor']);
		expect(tasks.find((t) => t.id === 'child')?.state).toBe('running');
	});

	it('terminates on a cycle that never reaches an anchor', () => {
		const live = { a: task('a', 'b'), b: task('b', 'a') };

		expect(withLiveDescendants([task('root')], live).map((t) => t.id)).toEqual(['root']);
	});
});
