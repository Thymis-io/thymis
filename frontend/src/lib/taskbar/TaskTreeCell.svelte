<script lang="ts">
	import { t } from 'svelte-i18n';
	import CirclePlus from 'lucide-svelte/icons/circle-plus';
	import CircleMinus from 'lucide-svelte/icons/circle-minus';
	import type { GlobalState } from '#lib/state.svelte.js';
	import type { TaskTreeRow } from '#lib/taskTree.js';
	import TaskNameLink from './TaskNameLink.svelte';
	import type { TaskTreeState } from './taskTreeState.svelte.js';

	interface Props {
		row: TaskTreeRow;
		globalState: GlobalState;
		tree: TaskTreeState;
	}

	let { row, globalState, tree }: Props = $props();

	// A task's line to its subtasks starts below its icon while they are shown.
	let subtaskLine = $derived(
		row.kind === 'task' && row.childCount > 0 && !row.collapsed ? row.task.id : null
	);
</script>

<!-- The lines from the ancestors down to their subtasks: clicking one collapses its task. -->
{#snippet line(id: string, cls: string)}
	<button
		class="line {cls}"
		class:hovered={tree.hovered === id}
		aria-label={$t('taskbar.collapse')}
		tabindex="-1"
		onmouseenter={() => (tree.hovered = id)}
		onmouseleave={() => (tree.hovered = null)}
		onclick={() => tree.toggleCollapsed(id)}
	></button>
{/snippet}

<div class="task-tree">
	{#each row.lines as treeLine, i (treeLine.parentId)}
		<div class="slot">
			{#if i === row.lines.length - 1}
				{@render line(treeLine.parentId, treeLine.continues ? 'elbow through' : 'elbow')}
			{:else if treeLine.continues}
				{@render line(treeLine.parentId, 'through')}
			{/if}
		</div>
	{/each}
	<div class="content">
		{#if subtaskLine}
			{@render line(subtaskLine, 'start')}
		{/if}
		{#if row.kind === 'task'}
			<TaskNameLink {globalState} task={row.task} />
			{#if row.childCount > 0}
				{@const id = row.task.id}
				<button
					class="subtasks-toggle"
					class:hovered={tree.hovered === id}
					title={row.collapsed ? $t('taskbar.expand') : $t('taskbar.collapse')}
					aria-expanded={!row.collapsed}
					onmouseenter={() => (tree.hovered = id)}
					onmouseleave={() => (tree.hovered = null)}
					onclick={() => tree.toggleCollapsed(id)}
				>
					{#if row.collapsed}
						<CirclePlus size={16} />
						{$t('taskbar.subtask-count', { values: { count: row.childCount } })}
					{:else}
						<CircleMinus size={16} />
					{/if}
				</button>
			{/if}
		{:else}
			{@const id = row.parentId}
			<button class="more-subtasks" onclick={() => tree.toggleExpanded(id)}>
				{row.expanded
					? $t('taskbar.show-less')
					: $t('taskbar.show-more', { values: { count: row.hidden } })}
			</button>
		{/if}
	</div>
</div>

<style lang="postcss">
	/* Indent per level; a task's line runs through the middle of its 18px icon. */
	.task-tree {
		--indent: 24px;
		--line-x: 8px;
		--line-w: 2px;
		display: flex;
		align-items: stretch;
	}
	/* Lines span the whole cell, padding and bottom border included, so they join across rows.
	   They take `top`/`bottom` from the cell but keep their static x inside the tree, which is
	   why nothing in between is positioned. */
	:global(td:has(> .task-tree)) {
		position: relative;
	}
	.slot {
		flex: 0 0 var(--indent);
	}
	.content {
		display: flex;
		align-items: center;
		gap: 6px;
	}

	.line {
		position: absolute;
		width: 18px;
		cursor: pointer;
		--color: var(--ds-border-strong);
	}
	.line.hovered {
		--color: var(--ds-text-dim);
	}
	/* The visible line, centred in the wider hit area. */
	.line::before,
	.line::after {
		content: '';
		position: absolute;
		box-sizing: border-box;
	}
	.through {
		top: -1px;
		bottom: -1px;
	}
	.through::before {
		left: var(--line-x);
		top: 0;
		bottom: 0;
		border-left: var(--line-w) solid var(--color);
	}
	.elbow {
		top: -1px;
		bottom: 50%;
	}
	.elbow.through {
		bottom: -1px;
	}
	/* The curve from the parent's line into the middle of this row. */
	.elbow::after {
		left: var(--line-x);
		top: 0;
		height: 50%;
		width: calc(var(--indent) - var(--line-x) - 2px);
		border-left: var(--line-w) solid var(--color);
		border-bottom: var(--line-w) solid var(--color);
		border-bottom-left-radius: 10px;
	}
	.elbow:not(.through)::after {
		height: 100%;
	}
	.start {
		top: calc(50% + 12px);
		bottom: -1px;
	}
	.start::before {
		left: var(--line-x);
		top: 0;
		bottom: 0;
		border-left: var(--line-w) solid var(--color);
	}

	.subtasks-toggle {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		color: var(--ds-text-mute);
		font-size: 12px;
		white-space: nowrap;
	}
	.subtasks-toggle:hover,
	.subtasks-toggle.hovered {
		color: var(--ds-text-dim);
	}
	.more-subtasks {
		color: var(--ds-text-mute);
		font-size: 12px;
		font-weight: 600;
		white-space: nowrap;
	}
	.more-subtasks:hover {
		color: var(--ds-text-dim);
		text-decoration: underline;
	}

	/* The "more" row continues the subtasks above it rather than being an entry: no separator
	   above it, no hover highlight, and little room. Padding stays even so the elbow, drawn to
	   the cell's middle, meets the text. */
	:global(tbody tr:has(+ tr .more-subtasks) > td) {
		border-bottom-color: transparent;
	}
	:global(tbody tr:has(.more-subtasks) > td) {
		padding-top: 3px;
		padding-bottom: 3px;
	}
	:global(table tbody tr:has(.more-subtasks):hover) {
		background: transparent;
	}
</style>
