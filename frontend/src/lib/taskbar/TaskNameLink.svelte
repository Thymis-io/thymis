<script lang="ts">
	import { goto } from '$app/navigation';
	import type { GlobalState } from '#lib/state.svelte.js';
	import type { TaskShort } from '#lib/taskstatus.js';
	import TaskbarName from './TaskbarName.svelte';

	interface Props {
		globalState: GlobalState;
		task: TaskShort;
	}

	let { globalState, task }: Props = $props();

	// Navigate to the task's details page. The name can contain its own
	// device/config links, so ignore clicks that land on an inner anchor.
	const openTask = (event: MouseEvent) => {
		if ((event.target as HTMLElement).closest('a')) return;
		goto(`/tasks/${task.id}`);
	};
</script>

<div
	class="task-name w-fit"
	role="link"
	tabindex="0"
	onclick={openTask}
	onkeydown={(e) => {
		if (e.key === 'Enter') goto(`/tasks/${task.id}`);
	}}
>
	<TaskbarName {globalState} {task} />
</div>

<style lang="postcss">
	.task-name {
		cursor: pointer;
	}
	.task-name:hover {
		text-decoration: underline;
	}
</style>
