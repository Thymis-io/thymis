import { describe, it, expect } from 'vitest';
import { monotonicProgressPercent, monotonicStepPercent } from './taskprogress';
import type { TaskProgress, TaskProgressStep } from './taskstatus';

const progressAt = (startMs: number, percent: number): TaskProgress => ({
	percent,
	step_key: 'switch',
	step_index: 0,
	step_count: 1,
	state: 'running',
	started_at: new Date(0).toISOString(),
	steps: [
		{
			key: 'switch',
			weight: 1,
			fraction: percent / 100,
			state: 'running',
			measure: 'estimated',
			started_at: new Date(startMs).toISOString(),
			estimate_seconds: 10,
			extrapolate_to: 0.97
		}
	]
});

describe('monotonic progress', () => {
	it('keeps the high-water mark when a later update measures less than the extrapolated bar', () => {
		const taskId = `monotonic-${Math.random()}`;
		const first = progressAt(0, 50);
		const extrapolated = monotonicProgressPercent(taskId, first, 20_000);
		expect(extrapolated).toBeCloseTo(97, 1);

		const measuredLater = progressAt(20_000, 60);
		expect(monotonicProgressPercent(taskId, measuredLater, 20_000)).toBeCloseTo(97, 1);
	});

	it('still moves forward and completes at 100', () => {
		const taskId = `monotonic-${Math.random()}`;
		expect(monotonicProgressPercent(taskId, progressAt(0, 50), 1_000)).toBeCloseTo(50, 1);
		expect(monotonicProgressPercent(taskId, progressAt(0, 80), 1_000)).toBeCloseTo(80, 1);

		const completed = progressAt(0, 80);
		completed.state = 'completed';
		completed.steps[0].state = 'completed';
		completed.steps[0].fraction = 1;
		expect(monotonicProgressPercent(taskId, completed, 1_000)).toBe(100);
	});

	it('applies the same high-water rule to a step', () => {
		const step = progressAt(0, 50).steps[0];
		expect(monotonicStepPercent('step-task', step, 0, 20_000)).toBeCloseTo(97, 1);
		const later: TaskProgressStep = { ...step, started_at: new Date(20_000).toISOString() };
		expect(monotonicStepPercent('step-task', later, 0, 20_000)).toBeCloseTo(97, 1);
	});
});
