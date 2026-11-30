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

/** Percent label for the step currently in flight, for compact UI hints. */
export const currentStep = (progress: TaskProgress | null | undefined) => {
	if (!progress || !progress.steps || progress.steps.length === 0) return null;
	const step = progress.steps[progress.step_index];
	if (!step) return null;
	return step;
};
