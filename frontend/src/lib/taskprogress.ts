import type { TaskProgress, TaskProgressStep } from './taskstatus.js';

/**
 * Fraction of a single step, advanced locally for time-estimated steps.
 *
 * Counter- and transfer-backed steps only move when the controller sends a
 * real update, so their bars reflect measured work rather than wall time.
 */
export const effectiveStepPercent = (step: TaskProgressStep, now: number = Date.now()): number => {
	let fraction = step.fraction;
	if (
		step.state === 'running' &&
		step.measure === 'estimated' &&
		step.estimate_seconds &&
		step.started_at
	) {
		const started = Date.parse(step.started_at);
		if (Number.isFinite(started)) {
			const elapsed = (now - started) / 1000;
			const cap = step.extrapolate_to ?? 0.97;
			// Time alone never completes a step; only the next real update can.
			fraction = Math.max(fraction, Math.min(cap, elapsed / Math.max(step.estimate_seconds, 1)));
		}
	}
	return Math.max(0, Math.min(100, fraction * 100));
};

/**
 * Composite progress for a task: the weight of every completed step plus the
 * current fraction of the step in flight. This is the same linear combination
 * the controller computes, extended with local time for estimated steps.
 */
export const effectiveProgressPercent = (
	progress: TaskProgress | null | undefined,
	now: number = Date.now()
): number | null => {
	if (!progress) return null;
	if (!progress.steps || progress.steps.length === 0) return progress.percent;

	let weighted = 0;
	let totalWeight = 0;
	for (const step of progress.steps) {
		weighted += step.weight * (effectiveStepPercent(step, now) / 100);
		totalWeight += step.weight;
	}
	if (totalWeight <= 0) return progress.percent;
	return Math.max(progress.percent, Math.max(0, Math.min(100, (weighted / totalWeight) * 100)));
};

const overallHighWater = new Map<string, number>();
const stepHighWater = new Map<string, number>();

/**
 * Overall percent that never moves backwards while a task is running.
 *
 * Server estimates can fall when nix discovers more work, and local time
 * extrapolation can temporarily run ahead of a later measured value. The
 * high-water mark keeps the bar honest in one direction until the task is
 * completed (100%) or fails (where the actual failure point matters more).
 */
export const monotonicProgressPercent = (
	taskId: string,
	progress: TaskProgress | null | undefined,
	now: number = Date.now()
): number | null => {
	const percent = effectiveProgressPercent(progress, now);
	if (percent === null) return null;
	if (progress?.state === 'completed') {
		overallHighWater.set(taskId, 100);
		return 100;
	}
	if (progress?.state === 'failed') {
		overallHighWater.delete(taskId);
		return percent;
	}
	const previous = overallHighWater.get(taskId) ?? 0;
	const next = Math.max(previous, percent);
	overallHighWater.set(taskId, next);
	return next;
};

/** Per-step variant, so the breakdown stays consistent with the overall bar. */
export const monotonicStepPercent = (
	taskId: string,
	step: TaskProgressStep,
	index: number,
	now: number = Date.now()
): number => {
	const percent = effectiveStepPercent(step, now);
	const key = `${taskId}:${index}:${step.key}`;
	if (step.state === 'failed') {
		stepHighWater.delete(key);
		return percent;
	}
	const previous = stepHighWater.get(key) ?? 0;
	const next = Math.max(previous, percent);
	stepHighWater.set(key, next);
	return next;
};

export const currentStep = (progress: TaskProgress | null | undefined) => {
	if (!progress || !progress.steps || progress.steps.length === 0) return null;
	const step = progress.steps[progress.step_index];
	if (!step) return null;
	return step;
};
