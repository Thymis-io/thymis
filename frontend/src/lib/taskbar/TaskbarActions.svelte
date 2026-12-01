<script lang="ts">
	import { t } from 'svelte-i18n';
	import { type TaskShort, cancelTask, retryTask } from '#lib/taskstatus.js';
	import { page } from '$app/state';
	import Ban from 'lucide-svelte/icons/ban';
	import Eye from 'lucide-svelte/icons/eye';
	import RotateCcw from 'lucide-svelte/icons/rotate-ccw';

	interface Props {
		task: TaskShort;
	}

	let { task }: Props = $props();

	const btnClass = 'ds-btn ds-btn-sm whitespace-nowrap flex items-center gap-1.5';
</script>

<div class="flex flex-row items-center justify-end gap-2">
	{#if task.state === 'pending' || task.state === 'running'}
		<button class={btnClass} onclick={() => cancelTask(task.id)}>
			<Ban size={14} />
			{$t('taskbar.cancel')}
		</button>
	{:else if task.state === 'completed' || task.state === 'failed'}
		<button class={btnClass} onclick={() => retryTask(task.id)}>
			<RotateCcw size={14} />
			{$t('taskbar.retry')}
		</button>
	{/if}
	<a class={btnClass} href="/tasks/{task.id}{page.url.search}">
		<Eye size={14} />
		{$t('taskbar.details')}
	</a>
</div>
