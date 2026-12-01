<script lang="ts">
	import { t } from 'svelte-i18n';
	import DataTable from '#lib/components/layout/DataTable.svelte';
	import RenderTimeAgo from '#lib/components/RenderTimeAgo.svelte';
	import RenderTimeDuration from '#lib/components/RenderTimeDuration.svelte';
	import type { GlobalState } from '#lib/state.svelte.js';
	import type { TaskShort } from '#lib/taskstatus.js';
	import {
		buildTaskTree,
		flattenSubtaskTree,
		flattenTaskTree,
		type TaskNode
	} from '#lib/taskTree.js';
	import TaskbarActions from './TaskbarActions.svelte';
	import TaskbarStatus from './TaskbarStatus.svelte';
	import TaskTreeCell from './TaskTreeCell.svelte';
	import { TaskTreeState } from './taskTreeState.svelte.js';

	interface Props {
		tasks: TaskShort[];
		globalState: GlobalState;
		/** Applies to top-level tasks; subtasks follow their root. */
		filter?: (root: TaskNode) => boolean;
		/** Show `tasks` as the subtasks of `parent`, its children at the top level. */
		parent?: TaskShort;
	}

	let { tasks, globalState, filter, parent }: Props = $props();

	const columnCount = 6;

	const tree = new TaskTreeState();

	let rows = $derived.by(() => {
		if (parent) return flattenSubtaskTree(parent, tasks, tree);
		const roots = buildTaskTree(tasks);
		return flattenTaskTree(filter ? roots.filter(filter) : roots, tree);
	});
</script>

<DataTable
	columns={[
		{ label: $t('taskbar.task-type') },
		{ label: $t('taskbar.status') },
		{ label: $t('task-details.submitted') },
		{ label: $t('taskbar.start-time') },
		{ label: $t('taskbar.duration') },
		{ label: $t('taskbar.actions'), align: 'right', class: 'w-px' }
	]}
	{rows}
	empty={$t('taskbar.empty')}
>
	{#snippet row(item)}
		{#if item.kind === 'more'}
			<td colspan={columnCount}>
				<TaskTreeCell row={item} {globalState} {tree} />
			</td>
		{:else}
			{@const task = item.task}
			<td>
				<TaskTreeCell row={item} {globalState} {tree} />
			</td>
			<td><TaskbarStatus {task} showProgress={false} /></td>
			<td>
				<RenderTimeAgo class="block" timestamp={task.submitted_time} minSeconds={1} />
			</td>
			<td>
				<RenderTimeAgo class="block" timestamp={task.start_time} minSeconds={1} />
			</td>
			<td>
				<RenderTimeDuration class="block" start={task.start_time} end={task.end_time} />
			</td>
			<td>
				<TaskbarActions {task} />
			</td>
		{/if}
	{/snippet}
</DataTable>
