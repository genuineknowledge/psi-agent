/**
 * spa-v2 interaction surface flags.
 *
 * **Temporarily off, deliberately**: the overview cards and template library keep their components,
 * fixtures and state; they are only removed from the main navigation and card stack so they can be
 * restored in one step. Set back to ``true`` to restore.
 */
export const SHOW_OVERVIEW_AND_TEMPLATES = false

/** Map a task list index → card-stack index (accounts for optional overview at 0). */
export function cardIndexForTask(taskIndex: number): number {
  return SHOW_OVERVIEW_AND_TEMPLATES ? taskIndex + 1 : taskIndex
}

/** Task at a card-stack index, or ``null`` when the slot is the overview card. */
export function taskAtCardIndex<T>(tasks: readonly T[], cardIndex: number): T | null {
  if (SHOW_OVERVIEW_AND_TEMPLATES) {
    if (cardIndex <= 0) return null
    return tasks[cardIndex - 1] ?? null
  }
  return tasks[cardIndex] ?? null
}
