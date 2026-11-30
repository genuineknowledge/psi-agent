import { BookOpen, ClipboardList, FileText, Grid2X2, Layers3, MessageCircle, Search, Zap } from "lucide-react";
import type { TaskTemplate } from "./model";

const BUILTIN_TEMPLATES = [
  { id: "leader-brief", icon: Layers3 },
  { id: "market-research", icon: Search },
  { id: "meeting-actions", icon: MessageCircle },
  { id: "feedback-insight", icon: Grid2X2 },
  { id: "gray-release", icon: FileText },
  { id: "signal-watch", icon: Zap },
];

export function builtinTemplates(t: (key: string) => string): TaskTemplate[] {
  return BUILTIN_TEMPLATES.map(({ id, icon }) => ({
    id,
    title: t(`template.${id}.title`),
    category: t(`template.${id}.category`),
    description: t(`template.${id}.description`),
    starterPrompt: t(`template.${id}.starterPrompt`),
    deliverables: t(`template.${id}.deliverables`).split(" · "),
    cadence: t(`template.${id}.cadence`),
    icon,
  }));
}

export const NEW_TASK_PRESETS = [
  { id: "learn", icon: BookOpen },
  { id: "sop", icon: ClipboardList },
  { id: "report", icon: Layers3 },
  { id: "research", icon: Search },
  { id: "meeting", icon: MessageCircle },
];
