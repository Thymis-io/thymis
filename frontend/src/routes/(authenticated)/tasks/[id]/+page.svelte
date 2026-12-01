<script lang="ts">
	import { t } from 'svelte-i18n';
	import type { PageData } from './$types';
	import MonospaceText from '#lib/components/MonospaceText.svelte';
	import RenderTimeAgo from '#lib/components/RenderTimeAgo.svelte';
	import RenderTimeDuration from '#lib/components/RenderTimeDuration.svelte';
	import {
		subscribedTask,
		subscribeTask,
		cancelTask,
		retryTask,
		aggregateTransfers,
		taskClock,
		type Task,
		type TaskShort,
		type TaskProcess,
		type TransferDirection
	} from '#lib/taskstatus.js';
	import { monotonicProgressPercent, monotonicStepPercent } from '#lib/taskprogress.js';
	import PageHead from '#lib/components/layout/PageHead.svelte';
	import { formatBytes } from '#lib/format.js';
	import Section from '#lib/components/layout/Section.svelte';
	import TaskbarName from '#lib/taskbar/TaskbarName.svelte';
	import TaskbarStatus from '#lib/taskbar/TaskbarStatus.svelte';
	import Copy from 'lucide-svelte/icons/copy';
	import Check from 'lucide-svelte/icons/check';
	import AlertTriangle from 'lucide-svelte/icons/triangle-alert';
	import Repeat from 'lucide-svelte/icons/repeat';
	import X from 'lucide-svelte/icons/x';
	import IconDownload from 'lucide-svelte/icons/download';
	import IconUpload from 'lucide-svelte/icons/upload';
	import IconTransfer from 'lucide-svelte/icons/arrow-left-right';

	interface Props {
		data: PageData;
	}

	let { data }: Props = $props();

	let task: Task | undefined = $derived(!$subscribedTask ? data.task : $subscribedTask);

	const cleanStdOut = (stdoutorerr: string) => stdoutorerr.replaceAll('\r[K', '');
	const escapeForDoubleQuotes = (str: string) => str.replaceAll(/["`\\$]/g, '\\$&');
	const needsDoubleQuotes = (str: string) =>
		str !== escapeForDoubleQuotes(str) || str.includes(' ');

	const transferLabels: Record<TransferDirection, string> = {
		download: 'task-details.transfer-download',
		upload: 'task-details.transfer-upload',
		other: 'task-details.transfer'
	};

	// Plain-language explanation of what the direction means, for directions
	// whose name alone does not tell where the bytes come from or go to.
	const transferHints: Partial<Record<TransferDirection, string>> = {
		download: 'task-details.transfer-download-hint',
		upload: 'task-details.transfer-upload-hint'
	};

	const transferIcons = {
		download: IconDownload,
		upload: IconUpload,
		other: IconTransfer
	};

	const buildCommand = (process: TaskProcess) => {
		if (!process.process_program || !process.process_args) return null;
		const env = process.process_env
			? Object.entries(process.process_env)
					.map(([key, value]) => `${key}="${escapeForDoubleQuotes(value)}"`)
					.join(' ') + ' '
			: '';
		const args = process.process_args
			.map((arg) => (needsDoubleQuotes(arg) ? `"${escapeForDoubleQuotes(arg)}"` : arg))
			.join(' ');
		return env + process.process_program + ' ' + args;
	};

	const processHasOutput = (process: TaskProcess) =>
		!!(
			process.process_stdout ||
			process.process_stderr ||
			process.nix_errors?.length ||
			process.nix_error_logs?.length ||
			process.nix_warning_logs?.length ||
			process.nix_notice_logs?.length ||
			process.nix_info_logs?.length
		);

	let copiedId = $state(false);
	const copyId = () => {
		if (!task) return;
		navigator.clipboard.writeText(task.id);
		copiedId = true;
		setTimeout(() => (copiedId = false), 2000);
	};

	let selectedProcess = $state(0);
	// Clamp selection if the process list changes (e.g. while running).
	let activeProcess = $derived(
		task?.processes && task.processes.length > 0
			? Math.min(selectedProcess, task.processes.length - 1)
			: 0
	);

	let transfers = $derived(aggregateTransfers(task?.processes));
	let overallProgress = $derived(
		task ? monotonicProgressPercent(task.id, task.progress, $taskClock) : null
	);
	let progressStepLabel = $derived(
		task?.progress?.step_key ? $t(`taskbar.step-${task.progress.step_key}`) : ''
	);

	$effect(() => {
		subscribeTask(data.task_id);
	});
</script>

{#snippet logBlock(title: string, code: string)}
	<div>
		<h4 class="log-label">{title}</h4>
		<MonospaceText {code} />
	</div>
{/snippet}

{#snippet processContent(process: TaskProcess)}
	{@const command = buildCommand(process)}
	<div class="flex flex-col gap-4">
		<div>
			<h4 class="log-label">{$t('task-details.command')}</h4>
			{#if command}
				<MonospaceText code={command} />
			{:else}
				<p class="muted-note">{$t('task-details.no-command')}</p>
			{/if}
		</div>

		{#if process.nix_errors && process.nix_errors.length > 0}
			{@render logBlock(
				$t('task-details.nix-errors'),
				process.nix_errors.map((error) => error.msg).join('\n')
			)}
		{/if}
		{#if process.nix_error_logs && process.nix_error_logs.length > 0}
			{@render logBlock($t('task-details.nix-errors'), process.nix_error_logs.join('\n'))}
		{/if}
		{#if process.nix_warning_logs && process.nix_warning_logs.length > 0}
			{@render logBlock($t('task-details.nix-warnings'), process.nix_warning_logs.join('\n'))}
		{/if}
		{#if process.nix_notice_logs && process.nix_notice_logs.length > 0}
			{@render logBlock($t('task-details.nix-notices'), process.nix_notice_logs.join('\n'))}
		{/if}
		{#if process.nix_info_logs && process.nix_info_logs.length > 0}
			{@render logBlock($t('task-details.nix-infos'), process.nix_info_logs.join('\n'))}
		{/if}
		{#if process.process_stdout}
			{@render logBlock($t('task-details.stdout'), cleanStdOut(process.process_stdout))}
		{/if}
		{#if process.process_stderr}
			{@render logBlock($t('task-details.stderr'), cleanStdOut(process.process_stderr))}
		{/if}

		{#if !processHasOutput(process)}
			<p class="muted-note">{$t('task-details.no-output')}</p>
		{/if}
	</div>
{/snippet}

<PageHead>
	{#snippet children()}
		{#if task}
			<div class="ds-page-title flex min-w-0 items-center">
				<TaskbarName globalState={data.globalState} task={task as TaskShort} iconSize={22} />
			</div>
			<TaskbarStatus task={task as TaskShort} showProgress={false} />
		{/if}
	{/snippet}

	{#snippet actions()}
		{#if task && (task.state === 'pending' || task.state === 'running')}
			<button class="ds-btn" onclick={() => cancelTask(task.id)}>
				<X size={'1rem'} class="min-w-4" />
				<span class="whitespace-nowrap">{$t('taskbar.cancel')}</span>
			</button>
		{:else if task && (task.state === 'completed' || task.state === 'failed')}
			<button class="ds-btn" onclick={() => retryTask(task.id)}>
				<Repeat size={'1rem'} class="min-w-4" />
				<span class="whitespace-nowrap">{$t('taskbar.retry')}</span>
			</button>
		{/if}
	{/snippet}
</PageHead>

{#if task}
	<div class="flex flex-col gap-4">
		{#if task.progress && task.progress.steps.length > 0}
			<Section title={$t('task-details.progress')}>
				<div class="progress-head">
					<span class="progress-percent">{Math.round(overallProgress ?? 0)}%</span>
					<span class="progress-step-name">{progressStepLabel}</span>
					{#if task.progress.eta_seconds != null && task.progress.state === 'running'}
						<span class="progress-eta"
							>{$t('task-details.progress-eta', {
								values: { time: Math.max(1, Math.round(task.progress.eta_seconds / 60)) }
							})}</span
						>
					{/if}
				</div>
				<div
					class="progress-track"
					role="progressbar"
					aria-valuemin="0"
					aria-valuemax="100"
					aria-valuenow={Math.round(overallProgress ?? 0)}
				>
					<span style="width: {overallProgress ?? 0}%"></span>
				</div>
				<div class="progress-steps">
					{#each task.progress.steps as step, i (i)}
						{@const stepPercent = monotonicStepPercent(task.id, step, i, $taskClock)}
						<div
							class="progress-step"
							class:active={step.state === 'running'}
							class:done={step.state === 'completed'}
						>
							<span class="step-name">{$t(`taskbar.step-${step.key}`)}</span>
							<div class="step-track" aria-hidden="true">
								<span style="width: {stepPercent}%"></span>
							</div>
							<span class="step-percent">{Math.round(stepPercent)}%</span>
						</div>
					{/each}
				</div>
			</Section>
		{/if}

		<!-- Overview: full-width metadata bar -->
		<Section title={$t('task-details.overview')}>
			<div class="meta">
				<div class="meta-item">
					<span class="meta-key">{$t('taskbar.status')}</span>
					<span class="meta-val"
						><TaskbarStatus task={task as TaskShort} showProgress={false} /></span
					>
				</div>
				<div class="meta-item">
					<span class="meta-key">{$t('task-details.task-id')}</span>
					<span class="meta-val mono flex items-center gap-2">
						{task.id}
						<button class="id-copy" onclick={copyId} title={$t('task-details.copy')}>
							{#if copiedId}
								<Check size={14} style="color: var(--ds-success)" />
							{:else}
								<Copy size={14} />
							{/if}
						</button>
					</span>
				</div>
				<div class="meta-item">
					<span class="meta-key">{$t('task-details.submitted')}</span>
					<span class="meta-val">
						<RenderTimeAgo timestamp={task.submitted_time} minSeconds={1} />
					</span>
				</div>
				<div class="meta-item">
					<span class="meta-key">{$t('task-details.started')}</span>
					<span class="meta-val">
						{#if task.start_time}
							<RenderTimeAgo timestamp={task.start_time} minSeconds={1} />
						{:else}
							<span class="muted-note">-</span>
						{/if}
					</span>
				</div>
				<div class="meta-item">
					<span class="meta-key">{$t('task-details.ended')}</span>
					<span class="meta-val">
						{#if task.end_time}
							<RenderTimeAgo timestamp={task.end_time} minSeconds={1} />
						{:else}
							<span class="muted-note">-</span>
						{/if}
					</span>
				</div>
				<div class="meta-item">
					<span class="meta-key">{$t('taskbar.duration')}</span>
					<span class="meta-val">
						{#if task.end_time}
							<RenderTimeDuration start={task.start_time} end={task.end_time} />
						{:else}
							<span class="muted-note">-</span>
						{/if}
					</span>
				</div>
				{#if task.parent_task_id}
					<div class="meta-item">
						<span class="meta-key">{$t('task-details.parent')}</span>
						<span class="meta-val mono">
							<a class="ds-link" href="/tasks/{task.parent_task_id}">{task.parent_task_id}</a>
						</span>
					</div>
				{/if}
				{#if task.children && task.children.length > 0}
					<div class="meta-item">
						<span class="meta-key">{$t('task-details.subtasks')}</span>
						<span class="meta-val mono flex flex-col gap-1">
							{#each task.children as child (child)}
								<a class="ds-link" href="/tasks/{child}">{child}</a>
							{/each}
						</span>
					</div>
				{/if}
			</div>
		</Section>

		{#if task.exception}
			<Section title={$t('task-details.exception')} class="exception-card">
				{#snippet header()}
					<AlertTriangle size={16} style="color: var(--ds-danger)" />
				{/snippet}
				<MonospaceText code={task.exception} />
			</Section>
		{/if}

		{#if transfers.length > 0}
			<Section title={$t('task-details.transfers')}>
				<div class="transfers">
					{#each transfers as transfer (transfer.direction)}
						{@const Icon = transferIcons[transfer.direction]}
						{@const hint = transferHints[transfer.direction]}
						{@const percent =
							transfer.expected > 0 ? Math.min(100, (transfer.done / transfer.expected) * 100) : 0}
						<div class="transfer">
							<div class="transfer-head">
								<div class="transfer-title">
									<span class="transfer-label">
										<Icon size={15} />
										{$t(transferLabels[transfer.direction])}
									</span>
									{#if hint}
										<span class="transfer-hint">{$t(hint)}</span>
									{/if}
								</div>
								<span class="transfer-size">
									{formatBytes(transfer.done)}
									<span class="transfer-size-sep">/</span>
									{formatBytes(transfer.expected)}
									<span class="transfer-percent">{Math.round(percent)}%</span>
								</span>
							</div>
							<div
								class="transfer-progress"
								role="progressbar"
								aria-label={$t(transferLabels[transfer.direction])}
								aria-valuemin="0"
								aria-valuemax="100"
								aria-valuenow={Math.round(percent)}
							>
								<span style="width: {percent}%"></span>
							</div>
							{#if transfer.running > 0 || transfer.failed > 0}
								<div class="transfer-meta">
									{#if transfer.running > 0}
										<span
											>{$t('task-details.transfer-active', {
												values: { count: transfer.running }
											})}</span
										>
									{/if}
									{#if transfer.failed > 0}
										<span class="transfer-failed"
											>{$t('task-details.transfer-failed', {
												values: { count: transfer.failed }
											})}</span
										>
									{/if}
								</div>
							{/if}
						</div>
					{/each}
				</div>
			</Section>
		{/if}

		<Section title={$t('task-details.submission-data')}>
			<MonospaceText
				code={JSON.stringify(task.task_submission_data || task.task_submission_data_raw, null, 2)}
				language={undefined}
			/>
		</Section>

		<Section title={$t('task-details.processes')}>
			{#if task.processes && task.processes.length > 0}
				{#if task.processes.length > 1}
					<div class="proc-tabs" role="tablist">
						{#each task.processes as process, i (process.process_index)}
							{@const hasError = !!(process.nix_errors?.length || process.nix_error_logs?.length)}
							<button
								type="button"
								role="tab"
								aria-selected={activeProcess === i}
								class="proc-tab"
								class:active={activeProcess === i}
								onclick={() => (selectedProcess = i)}
							>
								{$t('task-details.process', { values: { n: i + 1 } })}
								{#if hasError}
									<span class="proc-dot" title={$t('task-details.nix-errors')}></span>
								{/if}
							</button>
						{/each}
					</div>
				{/if}
				{@render processContent(task.processes[activeProcess])}
			{:else}
				<p class="muted-note">{$t('task-details.no-processes')}</p>
			{/if}
		</Section>
	</div>
{/if}

<style lang="postcss">
	.progress-head {
		display: flex;
		align-items: baseline;
		gap: 0.75rem;
		margin-bottom: 0.5rem;
	}
	.progress-percent {
		font-size: 1.35rem;
		font-weight: 700;
		font-variant-numeric: tabular-nums;
	}
	.progress-step-name {
		font-size: 0.85rem;
		color: var(--ds-text-mute);
	}
	.progress-eta {
		margin-left: auto;
		font-size: 0.8rem;
		color: var(--ds-text-mute);
	}
	.progress-track {
		width: 100%;
		height: 8px;
		border-radius: 999px;
		background: var(--ds-surface-2);
		overflow: hidden;
	}
	.progress-track span {
		display: block;
		height: 100%;
		border-radius: 999px;
		background: var(--ds-accent);
		transition: width 0.3s ease;
	}
	.progress-steps {
		display: flex;
		flex-direction: column;
		gap: 0.35rem;
		margin-top: 0.8rem;
	}
	.progress-step {
		display: grid;
		grid-template-columns: minmax(7rem, 12rem) 1fr 3rem;
		align-items: center;
		gap: 0.65rem;
		font-size: 0.8rem;
		color: var(--ds-text-mute);
	}
	.progress-step.active .step-name {
		color: var(--ds-text);
		font-weight: 600;
	}
	.progress-step.done .step-name {
		color: var(--ds-success);
	}
	.step-track {
		height: 5px;
		border-radius: 999px;
		background: var(--ds-surface-2);
		overflow: hidden;
	}
	.step-track span {
		display: block;
		height: 100%;
		border-radius: 999px;
		background: var(--ds-border);
		transition: width 0.3s ease;
	}
	.progress-step.active .step-track span {
		background: var(--ds-accent);
	}
	.progress-step.done .step-track span {
		background: var(--ds-success);
	}
	.step-percent {
		text-align: right;
		font-variant-numeric: tabular-nums;
	}
	.log-label {
		font-size: 12px;
		font-weight: 600;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--ds-text-mute);
		margin-bottom: 6px;
	}
	.muted-note {
		font-size: 13px;
		color: var(--ds-text-mute);
	}
	.transfers {
		display: flex;
		flex-direction: column;
		gap: 16px;
	}
	.transfer-head {
		display: flex;
		align-items: baseline;
		justify-content: space-between;
		gap: 12px;
	}
	.transfer-title {
		display: flex;
		flex-direction: column;
		gap: 3px;
		min-width: 0;
	}
	.transfer-hint {
		font-size: 12px;
		color: var(--ds-text-mute);
	}
	.transfer-label {
		display: inline-flex;
		align-items: center;
		gap: 7px;
		font-size: 12px;
		font-weight: 600;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--ds-text-dim);
	}
	.transfer-size {
		font-size: 13px;
		font-variant-numeric: tabular-nums;
		color: var(--ds-text);
		white-space: nowrap;
	}
	.transfer-size-sep {
		color: var(--ds-text-mute);
		margin: 0 1px;
	}
	.transfer-percent {
		margin-left: 8px;
		font-size: 12px;
		font-weight: 600;
		color: var(--ds-text-dim);
	}
	.transfer-progress {
		height: 6px;
		margin-top: 8px;
		border-radius: 999px;
		background: var(--ds-surface-2);
		overflow: hidden;
	}
	.transfer-progress span {
		display: block;
		height: 100%;
		border-radius: inherit;
		background: var(--ds-accent);
		transition: width 0.3s ease;
	}
	.transfer-meta {
		display: flex;
		gap: 12px;
		margin-top: 6px;
		font-size: 12px;
		color: var(--ds-text-mute);
	}
	.transfer-failed {
		color: var(--ds-danger);
	}
	/* full-width horizontal metadata bar */
	.meta {
		display: flex;
		flex-wrap: wrap;
		gap: 14px 40px;
	}
	.meta-item {
		display: flex;
		flex-direction: column;
		gap: 4px;
		min-width: 0;
	}
	.meta-key {
		font-size: 11.5px;
		font-weight: 600;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--ds-text-mute);
	}
	.meta-val {
		font-size: 13px;
		color: var(--ds-text);
	}
	.id-copy {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		padding: 3px;
		border-radius: 5px;
		color: var(--ds-text-mute);
		flex-shrink: 0;
		transition:
			background 0.12s,
			color 0.12s;
	}
	.id-copy:hover {
		background: var(--ds-surface-2);
		color: var(--ds-text);
	}
	.ds-link {
		color: var(--ds-accent);
		word-break: break-all;
	}
	.ds-link:hover {
		text-decoration: underline;
	}
	:global(.exception-card) {
		border-color: var(--ds-danger);
	}
	/* process tab strip */
	.proc-tabs {
		display: flex;
		flex-wrap: wrap;
		gap: 1px;
		border-bottom: 1px solid var(--ds-border);
		margin-bottom: 16px;
	}
	.proc-tab {
		display: inline-flex;
		align-items: center;
		gap: 7px;
		padding: 8px 14px;
		margin-bottom: -1px;
		border-bottom: 2px solid transparent;
		font-size: 13px;
		font-weight: 600;
		color: var(--ds-text-dim);
		transition:
			color 0.12s,
			border-color 0.12s;
	}
	.proc-tab:hover {
		color: var(--ds-text);
	}
	.proc-tab.active {
		color: var(--ds-accent-strong);
		border-bottom-color: var(--ds-accent);
	}
	.proc-dot {
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: var(--ds-danger);
	}
</style>
