import { SvelteSet } from 'svelte/reactivity';

/** What a task table remembers about its task tree. */
export class TaskTreeState {
	/** Tasks showing all their children instead of the first few. */
	readonly expanded = new SvelteSet<string>();
	/** Tasks hiding all their children. */
	readonly collapsed = new SvelteSet<string>();
	/** Task whose line to its subtasks is under the pointer, highlighted in every row it passes. */
	hovered = $state<string | null>(null);

	toggleExpanded(id: string) {
		if (!this.expanded.delete(id)) this.expanded.add(id);
	}

	toggleCollapsed(id: string) {
		if (!this.collapsed.delete(id)) this.collapsed.add(id);
		this.hovered = null;
	}
}
