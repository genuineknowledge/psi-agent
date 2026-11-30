import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronRight,
  Grid2X2,
  History,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Paperclip,
  Plus,
  Search,
  Send,
  Square,
  SquareStack,
  WifiOff,
  X,
} from "lucide-react";
import {
  FormEvent,
  PointerEvent as ReactPointerEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  type CardTransition,
  type ChatFile,
  type ChatMessage,
  type MainView,
  type MessageFeedback,
  type SidebarPanel,
  type Task,
  type TurnEffect,
  type TaskTemplate,
} from "./model";
import {
  filterTasksBySignal,
  pendingEntries,
  type TaskSignalKind,
} from "./taskSignals";
import { PendingList } from "./PendingList";
import {
  SHOW_OVERVIEW_AND_TEMPLATES,
  cardIndexForTask,
  taskAtCardIndex,
} from "./uiSurface";

import { builtinTemplates } from "./builtin-templates";

import { mobileHaptic, prefersReducedMotion } from "./client-feedback";
import {
  createSession,
  deleteSession,
  answerToolApproval,
  relocateSession,
  fetchHistory,
  fetchSessionTodos,
  fetchTodoSegment,
  GatewayTimeoutError,
  generateSummary,
  getAuthStatus,
  authLogout,
  RecipientsChangedError,
  listAis,
  listSessions,
  listSummaries,
  listTitles,
  listTodoSegments,
  readWorkspaceFile,
  setTitle,
  setTodoSegmentLabel,
  type AiInfo,
  type RecipientsGuard,
  type SessionInfo,
  type TodoSegmentDetail,
  type TodoSegmentSummary,
} from "../services/api";
import {
  ensureDefaultAi,
  hydrateAiForSessions,
  isPlaceholderAi,
  pickPreferredAi,
  readStoredAiId,
  writeStoredAiId,
} from "../services/bootstrapAi";
import { looksLikeAuthTokenFailure } from "../services/authExpired";
import { isQuotaMarker, looksLikeFreeQuotaExceeded } from "../services/quotaExceeded";
import { notifyAuthChanged } from "../services/useAuthAccount";
import { chatFileToFile, filesToChatFiles } from "../services/chatFiles";
import {
  applyApprovedSwitch,
  checkModelSwitch,
  ensureExactDefaultAi,
  resolveBoundAi,
  sessionMatchesPreview,
  verifyFreshTarget,
  type BackendRef,
  type BlockedReason,
  type ModelSwitchPlan,
} from "../services/modelSwitch";
import {
  restoreRetryAttachments,
  submitBlockedReason,
  type UnresolvedAttachment,
} from "../services/retryAttachments";
import { RetryReconcileDialog } from "./RetryReconcileDialog";
import { ToolApprovalDialog } from "./ToolApprovalDialog";
import {
  bringTaskToFront,
  loadPinnedTaskIds,
  prunePinnedTaskIds,
  savePinnedTaskIds,
  sortTasksByPin,
  togglePinnedTaskId,
} from "../services/pinnedTasks";
import { filesFromClipboard } from "../services/clipboardFiles";
import { useComposerFileDrop } from "../services/composerFileDrop";
import { onComposerEnterKey } from "../services/composerKeys";
import {
  buildQueuedSend,
  type QueuedSend,
} from "../services/queuedSend";
import { streamSessionChat, type ApprovalRequest, type StreamHandlers } from "../services/chatStream";
import { SseIdleTimeoutError } from "../services/sse";
import { useGatewayHealth } from "../services/useGatewayHealth";
import {
  appendContentSegment,
  contentSegmentsStart,
  sealContentBeforeTools,
  settleContentSegments,
  streamSegmentBodies,
  type ContentSegments,
} from "../services/contentSegments";
import { applyProgressEvent, progressLogStart, type ProgressLog } from "../services/turnProgress";
import {
  historyToChat,
  historyToDeliverables,
  markMissingPack,
  sessionToTask,
  shortTitleOf,
  applySessionAttention,
  titleFromHistoryMessages,
  titleFromPrompt,
  withDeliverables,
  withHistoricalDeliverables,
  withCompletedTurn,
  withTodoProgress,
} from "../services/sessionBridge";
import { normalizeFailedTurns } from "../services/messageTurn";
import {
  addPendingDeliveries,
  clearPendingDeliveries,
  pendingDeliveriesFor,
  remapPendingDeliveries,
} from "../services/pendingDeliveries";
import { displayTaskStatusLabel } from "../services/sessionBridge";
import PathPickerDialog from "../components/PathPickerDialog";

import {
  AgentMark,
  BrandLogo,
  TreasureVisual,
} from "./primitives";

import {
  CompactOverviewContext,
  CompactTaskContext,
  OverviewCard,
  TaskCard,
  TaskRow,
} from "./task-cards";

import { TaskFocusDetails } from "./task-focus-details";
import { FocusChatThread } from "./focus-chat-thread";
import { ExecutionStepsPanel } from "./execution-steps-panel";

import { ArtifactDrawer } from "./workspace-overlays";

import { NewTaskWorkspace, TemplateLibrary } from "./secondary-views";
import UserHub from "../components/user-hub/UserHub";
import AuthExpiredDialog from "../components/user-hub/AuthExpiredDialog";
import QuotaExceededDialog from "../components/user-hub/QuotaExceededDialog";
import ModelSwitchDialog from "./ModelSwitchDialog";
import FirstRunGuide from "../components/FirstRunGuide";
import FirstRunSpotlight from "../components/FirstRunSpotlight";
import TaskStatusTip from "../components/TaskStatusTip";
import { collectDeliverableFiles } from "../utils/filePreviewUtils";
import { LANGUAGES, translate, useI18n } from "../i18n";

type ModelSwitchChoice = "continue" | "fresh" | "cancel";
type ModelSwitchRequest = {
  cardId: string;
  plan: ModelSwitchPlan;
  /** Re-prompt: the pool or the Gateway moved while the user was deciding. */
  stale: boolean;
  resolve: (choice: ModelSwitchChoice) => void;
};

/** Checks / re-prompts a single send may go through before it gives up. */
const MODEL_SWITCH_MAX_ATTEMPTS = 3;

type Props = {
  workspace: string;
  /** Memory-area root from ``GET /defaults.appdata`` (settings display). */
  appdataPath?: string;
  /** Step 2: from GET /defaults.agent — passed to POST /sessions (not tool I/O). */
  defaultAgent?: string;
  onChangeWorkspace?: () => void;
  onChangeAgent?: () => void;
};

export default function HaiTunAgentWorkspace({
  workspace,
  appdataPath = "",
  defaultAgent = "",
  onChangeWorkspace,
  onChangeAgent,
}: Props) {
  const { t, language } = useI18n();
  const quickActions = [t("quickAction.blockers"), t("quickAction.nudge"), t("quickAction.conclusion")];
  const [tasks, setTasks] = useState<Task[]>([]);
  /** Client-only pin order for sidebar history (AppData-scoped localStorage). */
  const [pinnedTaskIds, setPinnedTaskIds] = useState<string[]>(() => loadPinnedTaskIds());
  const [customTemplates, setCustomTemplates] = useState<TaskTemplate[]>([]);
  const templates = useMemo(() => [...builtinTemplates(t), ...customTemplates], [t, customTemplates]);
  const [aiId, setAiId] = useState<string | null>(null);
  const [bootReady, setBootReady] = useState(false);
  /** Only open Hub models when no AI is available after open-and-use (not on every refresh). */
  const [openModelsOnce, setOpenModelsOnce] = useState(false);
  /** First-run guide: shows only for a fresh workspace with no historical tasks. */
  const [firstRunOpen, setFirstRunOpen] = useState(false);
  const [firstRunSpotlightStep, setFirstRunSpotlightStep] = useState<0 | 1 | 2 | 3 | 4>(0);
  const [isFirstRunUser, setIsFirstRunUser] = useState(false);
  const [taskStatusTipVisible, setTaskStatusTipVisible] = useState(false);
  const taskStatusTipAcknowledgedRef = useRef(false);
  const taskStatusTipTaskIdRef = useRef<string | null>(null);
  const [hubOpenNonce, setHubOpenNonce] = useState(0);
  const [currentIndex, setCurrentIndex] = useState(0);
  const currentIndexRef = useRef(currentIndex);
  currentIndexRef.current = currentIndex;
  /** Watchdog: polls /health, shows the disconnect banner, and reports recovery. */
  const gatewayHealth = useGatewayHealth();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [sidebarPanel, setSidebarPanel] = useState<SidebarPanel>(null);
  const [artifactTask, setArtifactTask] = useState<Task | null>(null);
  const [artifactListMode, setArtifactListMode] = useState<"new" | "history">("new");
  const [artifactInitialFile, setArtifactInitialFile] = useState<string | undefined>(undefined);
  const [mainView, setMainView] = useState<MainView>("workspace");
  const [newTaskReturnView, setNewTaskReturnView] = useState<MainView>("workspace");
  const [newTaskReturnExpanded, setNewTaskReturnExpanded] = useState(false);
  const [newTaskSession, setNewTaskSession] = useState(0);
  const [newTaskDraft, setNewTaskDraft] = useState("");
  const [newTaskCategory, setNewTaskCategory] = useState("");
  const [messages, setMessages] = useState<Record<string, ChatMessage[]>>(() => ({
    overview: [{ role: "agent", text: t("app.overviewWelcome") }],
  }));
  useEffect(() => {
    setMessages((current) => {
      const overview = current.overview;
      if (!overview || overview[0]?.text === t("app.overviewWelcome")) return current;
      return { ...current, overview: [{ role: "agent", text: t("app.overviewWelcome") }] };
    });
  }, [t]);
  const [chatDrafts, setChatDrafts] = useState<Record<string, string>>({});
  const [chatAttachments, setChatAttachments] = useState<Record<string, File[]>>({});
  /** Attachments a retry could not restore, per card. They block submit until reselected or removed. */
  const [unresolvedAttachments, setUnresolvedAttachments] = useState<Record<string, UnresolvedAttachment[]>>({});
  const unresolvedAttachmentsRef = useRef<Record<string, UnresolvedAttachment[]>>({});
  unresolvedAttachmentsRef.current = unresolvedAttachments;
  /** Retry waiting for the user's reconcile decision; bound to the card it was opened from. */
  const [reconcile, setReconcile] = useState<null | { cardId: string; userIndex: number; effects: TurnEffect[] }>(null);
  const [approvals, setApprovals] = useState<{ cardId: string; request: ApprovalRequest }[]>([]);
  const retryBusyRef = useRef(false);
  const [chatExpanded, setChatExpanded] = useState(false);
  const [contextPanelCollapsed, setContextPanelCollapsed] = useState(true);
  const [streamingCards, setStreamingCards] = useState<Record<string, boolean>>({});
  /** Refs for the reconnect resync: it must see the latest list/stream state
   *  without re-subscribing on every render. */
  const tasksRef = useRef<Task[]>([]);
  tasksRef.current = tasks;
  const streamingCardsRef = useRef<Record<string, boolean>>({});
  streamingCardsRef.current = streamingCards;
  /** Follow-up typed while a turn is streaming — auto-sends when that turn ends (Cursor-style). */
  const [queuedSends, setQueuedSends] = useState<Record<string, QueuedSend | null>>({});
  const queuedSendsRef = useRef<Record<string, QueuedSend | null>>({});
  /** Growing process lines ("planning next step" + sealed steps); kept per card so background turns stay live. */
  const [turnProgressLogs, setTurnProgressLogs] = useState<Record<string, ProgressLog | null>>({});
  /** Raw thinking prose shown live until the final body starts. */
  const [liveThinkingByCard, setLiveThinkingByCard] = useState<Record<string, string>>({});
  const [dragX, setDragX] = useState(0);
  const [isDragging, setIsDragging] = useState(false);
  const [cardTransition, setCardTransition] = useState<CardTransition | null>(null);
  /** Soft fade when switching tasks while already in focus (not the heavy swipe theater). */
  const [focusSoftEnter, setFocusSoftEnter] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [globalSearch, setGlobalSearch] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [templateSearchSeed, setTemplateSearchSeed] = useState("");
  const dragOrigin = useRef<number | null>(null);
  const transitionTimer = useRef<number | null>(null);
  const softEnterTimer = useRef<number | null>(null);
  /** Bumped to cancel a pending double-rAF expand after sidebar select. */
  const expandFocusGenRef = useRef(0);
  const toastTimer = useRef<number | null>(null);
  const globalSearchRef = useRef<HTMLInputElement | null>(null);
  const activeChatInputRef = useRef<HTMLTextAreaElement | null>(null);
  const attachInputRef = useRef<HTMLInputElement | null>(null);
  /** Per-card AbortControllers: starting a new task must not abort another task's stream. */
  const abortByCardRef = useRef<Record<string, AbortController>>({});
  /** Bumped per card each runChatTurn so a superseded/aborted turn cannot keep appending deltas. */
  const streamEpochByCardRef = useRef<Record<string, number>>({});
  /** Accumulate SSE reasoning (thinking + tool markers) for the post-turn thinking expand. */
  const turnReasoningByCardRef = useRef<Record<string, string>>({});
  /** Sealed tool one-liners for the current turn (mirrors progress log ``lines``). */
  const turnToolsByCardRef = useRef<Record<string, string[]>>({});
  /** Content segments across tool rounds — interim bubble + last segment as final. */
  const turnContentSegByCardRef = useRef<Record<string, ContentSegments>>({});
  /** After Stop, block that card's submit briefly — Stop↔Send swap under the same click would re-send the restored draft. */
  const suppressSubmitUntilByCardRef = useRef<Record<string, number>>({});
  /** Latest sendMessage — finally/flush must not close over a stale messages snapshot. */
  const sendMessageRef = useRef<
    (
      text: string,
      cardId?: string,
      files?: File[],
      opts?: { bypassSuppress?: boolean },
    ) => Promise<void>
  >(async () => {});
  /**
   * Follow-up waiting for turnOk bookkeeping (`refreshHistory`) before auto-send.
   * Deliberate: a successful turn must not send the next message before history syncs, or the epoch is
   * bumped and the deliverable/summary read-back is skipped. An auth failure does not come here (the input
   * is refilled), so it cannot hit 401 twice in a row.
   */
  const deferredQueueFlushRef = useRef<Record<string, QueuedSend>>({});
  const historyLoadedRef = useRef<Set<string>>(new Set(["overview"]));
  /** Task ids with an in-flight GET /history (sidebar → focus empty-state spinner). */
  const [historyLoadingIds, setHistoryLoadingIds] = useState(() => new Set<string>());
  /** Invalidate in-flight todo polls so a late streaming refresh cannot reopen the outputs-and-confirmation phase. */
  const todoRefreshSeqRef = useRef<Record<string, number>>({});
  /** Todo sub-task segments per session (newest first). */
  const [todoSegmentsByTask, setTodoSegmentsByTask] = useState<Record<string, TodoSegmentSummary[]>>({});
  /** ``live`` or a closed segment id — controls left-pane checklist projection. */
  const [todoSegmentSelection, setTodoSegmentSelection] = useState<Record<string, string>>({});
  const segmentDetailCacheRef = useRef<Record<string, TodoSegmentDetail>>({});
  /** Relocate: pick destination workspace, then agent package. */
  const [relocatePick, setRelocatePick] = useState<null | {
    task: Task;
    step: "workspace" | "agent";
    workspace?: string;
  }>(null);

  const cards = useMemo(() => {
    const taskCards = tasks.map((task) => ({ id: task.id, title: task.shortTitle }));
    return SHOW_OVERVIEW_AND_TEMPLATES
      ? [{ id: "overview", title: t("app.overview") }, ...taskCards]
      : taskCards;
  }, [tasks]);
  const currentTask = taskAtCardIndex(tasks, currentIndex);
  const currentCard = cards[currentIndex] ?? cards[0];
  const currentChatDraft = currentCard ? (chatDrafts[currentCard.id] ?? "") : "";
  const pendingTasks = filterTasksBySignal(tasks, "pending");
  const pendingCount = pendingEntries(tasks).length;
  const deliveryTasks = filterTasksBySignal(tasks, "deliveries");
  const workingTasks = filterTasksBySignal(tasks, "working");
  const pinnedIdSet = useMemo(() => new Set(pinnedTaskIds), [pinnedTaskIds]);
  const normalizedSearch = globalSearch.trim().toLocaleLowerCase("zh-CN");
  const taskSearchResults = normalizedSearch
    ? sortTasksByPin(
      tasks.filter((task) => `${task.title}${task.shortTitle}${task.category}${task.summary}${task.statusLabel}${task.deliverables.join(" ")}`.toLocaleLowerCase("zh-CN").includes(normalizedSearch)),
      pinnedTaskIds,
    ).slice(0, 4)
    : [];
  const templateSearchResults = SHOW_OVERVIEW_AND_TEMPLATES && normalizedSearch
    ? templates.filter((template) => `${template.title}${template.category}${template.description}${template.starterPrompt}${template.deliverables.join(" ")}`.toLocaleLowerCase("zh-CN").includes(normalizedSearch)).slice(0, 4)
    : [];

  const showToast = useCallback((message: string, ms = 2600) => {
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    setToast(message);
    toastTimer.current = window.setTimeout(() => setToast(null), ms);
  }, []);

  /** Turn errors that mean "the connection went away", not "the model failed". */
  const describeConnectionError = useCallback((e: unknown): string => {
    if (e instanceof SseIdleTimeoutError || e instanceof GatewayTimeoutError) {
      gatewayHealth.probeNow();
      return t("app.connectionLost");
    }
    return e instanceof Error ? e.message : String(e);
  }, [gatewayHealth, t]);

  /**
   * Bump on new dialogue only (DeepSeek-style MRU) — not on sidebar click.
   * Keeps the focused card on the same Session when the array shifts.
   */
  const bumpTaskToTop = useCallback((taskId: string) => {
    setTasks((current) => {
      const next = bringTaskToFront(current, taskId);
      if (next === current) return current;
      const focused = taskAtCardIndex(current, currentIndexRef.current);
      const focusedId = focused?.id;
      if (focusedId) {
        const newTaskIdx = next.findIndex((item) => item.id === focusedId);
        if (newTaskIdx >= 0) {
          const newCardIdx = cardIndexForTask(newTaskIdx);
          if (newCardIdx !== currentIndexRef.current) {
            queueMicrotask(() => setCurrentIndex(newCardIdx));
          }
        }
      }
      return next;
    });
  }, []);

  const refreshTodos = useCallback(async (taskId: string, streaming = false) => {
    if (taskId === "overview") return null;
    const seq = (todoRefreshSeqRef.current[taskId] ?? 0) + 1;
    todoRefreshSeqRef.current[taskId] = seq;
    try {
      const data = await fetchSessionTodos(taskId);
      if (todoRefreshSeqRef.current[taskId] !== seq) return null;
      const todos = Array.isArray(data.todos) ? data.todos : [];
      setTasks((current) =>
        current.map((task) => {
          if (task.id !== taskId) return task;
          return withTodoProgress(task, todos, {
            streaming,
            // Starting a stream clears settled; idle poll keeps prior settled flag.
            turnSettled: streaming ? false : task.turnSettled,
          }, language);
        }),
      );
      return todos;
    } catch {
      // Missing file / transient — keep previous steps.
      return null;
    }
  }, []);

  const clearSegmentDetailCache = useCallback((taskId: string) => {
    const prefix = `${taskId}:`;
    for (const key of Object.keys(segmentDetailCacheRef.current)) {
      if (key.startsWith(prefix)) delete segmentDetailCacheRef.current[key];
    }
  }, []);

  const refreshTodoSegments = useCallback(async (taskId: string) => {
    if (taskId === "overview") return;
    try {
      const segs = await listTodoSegments(taskId);
      clearSegmentDetailCache(taskId);
      setTodoSegmentsByTask((current) => ({ ...current, [taskId]: segs }));
    } catch {
      // Segments optional for older sessions.
    }
  }, [clearSegmentDetailCache]);

  const selectTodoSegment = useCallback(async (taskId: string, segmentId: string) => {
    if (segmentId === "live") {
      setTodoSegmentSelection((current) => ({ ...current, [taskId]: "live" }));
      return;
    }
    const cacheKey = `${taskId}:${segmentId}`;
    try {
      let detail = segmentDetailCacheRef.current[cacheKey];
      if (!detail) {
        detail = await fetchTodoSegment(taskId, segmentId);
        segmentDetailCacheRef.current[cacheKey] = detail;
      }
      setTodoSegmentSelection((current) => ({ ...current, [taskId]: segmentId }));
    } catch (e) {
      showToast(e instanceof Error ? e.message : t("app.toastLoadSegmentFailed"));
    }
  }, [showToast]);

  const focusChecklistTask = useCallback((task: Task | null): Task | null => {
    if (!task) return null;
    const sel = todoSegmentSelection[task.id] ?? "live";
    if (sel === "live") return task;
    const cached = segmentDetailCacheRef.current[`${task.id}:${sel}`];
    if (!cached) return task;
    return withTodoProgress(task, cached.todos, { streaming: false, turnSettled: true }, language);
  }, [todoSegmentSelection]);

  const refreshTaskSummary = useCallback((cardId: string, userText: string, assistantText: string) => {
    const user = userText.trim();
    const asst = assistantText.trim();
    if (!user && !asst) return;
    // Opening a task is not a turn the user asked for. The Gateway refuses this call
    // (409 recipients_changed) unless the session's stored approval matches the receivers
    // that are live, so old excerpts never reach an unapproved backend; a refusal is
    // simply "no summary now" and the next approved turn refreshes it.
    void generateSummary(cardId, user.slice(0, 800), asst.slice(0, 2000))
      .then(async (res) => {
        if (!res?.summary?.trim()) return;
        const summary = res.summary.trim();
        setTasks((current) =>
          current.map((task) => (task.id === cardId ? { ...task, summary } : task)),
        );
        // Reuse the turn summary as the open segment label when present.
        try {
          const segs = await listTodoSegments(cardId);
          setTodoSegmentsByTask((current) => ({ ...current, [cardId]: segs }));
          const open = segs.find((s) => !s.closed_at);
          if (!open) return;
          const firstLine = summary.split(/[。！？\n]/u)[0]?.trim() || summary;
          await setTodoSegmentLabel(cardId, open.id, firstLine);
          const refreshed = await listTodoSegments(cardId);
          setTodoSegmentsByTask((current) => ({ ...current, [cardId]: refreshed }));
        } catch {
          // Label patch is best-effort.
        }
      })
      .catch(() => {});
  }, []);

  /**
   * DeepSeek-style: title = first user bubble.
   * Deliberate: without a user message it does **not** default to "new task": `ensureHistory` /
   * `refreshHistory` running before the first row is written would see an empty chat and overwrite
   * createTask's optimistic title. Only after a Stop rollback does `emptyMeansDefault` fall back to the default.
   */
  const applyTitleFromChat = useCallback(
    (taskId: string, chat: ChatMessage[], opts?: { emptyMeansDefault?: boolean }) => {
      const hasUser = chat.some((m) => m.role === "user" && (m.text ?? "").trim());
      if (!hasUser && !opts?.emptyMeansDefault) return;
      const title = titleFromHistoryMessages(chat, language);
      void setTitle(taskId, title).catch(() => {});
      setTasks((current) =>
        current.map((task) =>
          task.id === taskId
            ? { ...task, title, shortTitle: shortTitleOf(title, 10, language) }
            : task,
        ),
      );
    },
    [language],
  );

  const ensureHistory = useCallback(async (taskId: string) => {
    if (taskId === "overview" || historyLoadedRef.current.has(taskId)) return;
    historyLoadedRef.current.add(taskId);
    setHistoryLoadingIds((prev) => {
      if (prev.has(taskId)) return prev;
      const next = new Set(prev);
      next.add(taskId);
      return next;
    });
    try {
      const hist = await fetchHistory(taskId);
      const chat = normalizeFailedTurns(historyToChat(hist));
      const { names, paths } = historyToDeliverables(hist);
      setMessages((current) => ({
        ...current,
        [taskId]: chat.length ? chat : (current[taskId] ?? []),
      }));
      applyTitleFromChat(taskId, chat);
      let lastUserText = "";
      let lastAgentText = "";
      setTasks((current) =>
        current.map((task) => {
          if (task.id !== taskId) return task;
          let next = names.length ? withHistoricalDeliverables(task, names, paths, language) : task;
          if (names.length) {
            const pending = pendingDeliveriesFor(task.id).filter((name) => names.includes(name));
            if (pending.length) next = { ...next, newDeliverables: pending, deliveryState: "ready" };
          }
          if (chat.length) {
            const lastAgent = [...chat].reverse().find((m) => m.role === "agent" && !m.failed);
            const lastUser = [...chat].reverse().find((m) => m.role === "user" && !m.failed);
            if (lastAgent) {
              lastAgentText = lastAgent.text;
              lastUserText = lastUser?.text ?? "";
              next = withCompletedTurn({
                ...next,
                updated: names.length ? t("app.updatedHistorySyncDeliverables") : t("app.updatedHistorySync"),
              }, undefined, language);
            }
          }
          return next;
        }),
      );
      await refreshTodos(taskId);
      await refreshTodoSegments(taskId);
      // Missing / placeholder summary → one LLM pass (not a raw reply slice).
      setTasks((current) => {
        const task = current.find((t) => t.id === taskId);
        const placeholder =
          !task?.summary?.trim()
          || LANGUAGES.some((lang) =>
            task.summary.startsWith(translate(lang, "session.summaryPlaceholder").split(/[。.]/)[0]!)
            || task.summary.startsWith(translate(lang, "app.taskReceivedSummary", { text: "" }).replace(/“”$/, "")));
        if (placeholder && (lastUserText || lastAgentText)) {
          refreshTaskSummary(taskId, lastUserText, lastAgentText);
        }
        return current;
      });
    } catch (e) {
      historyLoadedRef.current.delete(taskId);
      showToast(e instanceof Error ? e.message : t("app.toastHistoryLoadFailed"));
    } finally {
      setHistoryLoadingIds((prev) => {
        if (!prev.has(taskId)) return prev;
        const next = new Set(prev);
        next.delete(taskId);
        return next;
      });
    }
  }, [applyTitleFromChat, refreshTodos, refreshTodoSegments, refreshTaskSummary, showToast]);

  /** Re-read the authoritative /history after a turn so sends always surface. */
  const refreshHistory = useCallback(async (taskId: string) => {
    if (taskId === "overview") return;
    try {
      const hist = await fetchHistory(taskId);
      const chat = normalizeFailedTurns(historyToChat(hist));
      const { names, paths } = historyToDeliverables(hist);
      setMessages((current) => ({
        ...current,
        [taskId]: chat.length ? chat : (current[taskId] ?? []),
      }));
      applyTitleFromChat(taskId, chat);
      setTasks((current) =>
        current.map((task) => {
          if (task.id !== taskId || !names.length) return task;
          let next = withHistoricalDeliverables(task, names, paths, language);
          const pending = pendingDeliveriesFor(taskId).filter((name) => names.includes(name));
          if (pending.length) next = { ...next, newDeliverables: pending, deliveryState: "ready" };
          return next;
        }),
      );
      historyLoadedRef.current.add(taskId);
    } catch {
      // Keep the current state; ensureHistory retries the next time the card opens
    }
  }, [applyTitleFromChat]);

  /** Re-read which Method questions still wait. An answered one drops out here.
   *  Only attention fields change; titles, summaries and messages stay as they are. */
  const refreshAttentions = useCallback(async () => {
    try {
      const sessions = await listSessions();
      const byId = new Map(sessions.map((session) => [session.id, session]));
      setTasks((current) =>
        current.map((task) => {
          const session = byId.get(task.id);
          if (!session) return task;
          return markMissingPack(applySessionAttention(task, session, language), session, language);
        }),
      );
    } catch {
      // Next turn or reconnect refreshes again; the list just stays as it was.
    }
  }, [language]);

  /** Re-read the server view after a reconnect: sessions may have been created
   *  elsewhere and the open turn may have finished while this tab was asleep.
   *  Deliberately does not touch an in-flight turn's message list. */
  const resyncAfterReconnect = useCallback(async () => {
    try {
      const [sessions, titles, summaries] = await Promise.all([
        listSessions(),
        listTitles(),
        listSummaries().catch(() => ({}) as Record<string, string>),
      ]);
      const byId = new Map(sessions.map((s) => [s.id, s]));
      setTasks((current) => {
        const existingIds = new Set(current.map((task) => task.id));
        const kept = current
          .filter((task) => byId.has(task.id))
          .map((task) => {
            const session = byId.get(task.id)!;
            const title = titles[session.id] || task.title;
            const summary = summaries[session.id] || task.summary;
            return markMissingPack(
              applySessionAttention(
                { ...task, title, shortTitle: shortTitleOf(title, 10, language), summary },
                session,
                language,
              ),
              session,
              language,
            );
          });
        const added = sessions
          .filter((session) => !existingIds.has(session.id))
          .map((session) => {
            const pending = pendingDeliveriesFor(session.id);
            return sessionToTask(
              session,
              titles[session.id] || t("app.newTaskDefault"),
              {
                ...(summaries[session.id] ? { summary: summaries[session.id] } : {}),
                ...(pending.length
                  ? { newDeliverables: pending, deliveryState: "ready" as const }
                  : {}),
              },
              language,
            );
          })
          .reverse();
        return [...added, ...kept];
      });
      const current = taskAtCardIndex(tasksRef.current, currentIndexRef.current);
      const streaming = Object.values(streamingCardsRef.current).some(Boolean);
      if (current && !streaming && historyLoadedRef.current.has(current.id)) {
        await refreshHistory(current.id);
      }
    } catch {
      // Still flaky; the watchdog will probe again and bump the nonce.
    }
  }, [language, refreshHistory, t]);

  const lastReconnectNonceRef = useRef(0);
  useEffect(() => {
    if (!gatewayHealth.reconnectNonce) return;
    if (lastReconnectNonceRef.current === gatewayHealth.reconnectNonce) return;
    lastReconnectNonceRef.current = gatewayHealth.reconnectNonce;
    showToast(t("app.gatewayReconnected"));
    void resyncAfterReconnect();
  }, [gatewayHealth.reconnectNonce, resyncAfterReconnect, showToast, t]);

  // While Agent runs, poll todos so middle step updates mid-turn (tool writes file).
  // Pass streaming=true so the outputs-and-confirmation phase stays working until the turn ends.
  useEffect(() => {
    const streamingIds = Object.keys(streamingCards);
    if (!streamingIds.length) return;
    for (const cardId of streamingIds) {
      void refreshTodos(cardId, true);
      void refreshTodoSegments(cardId);
    }
    const id = window.setInterval(() => {
      for (const cardId of streamingIds) {
        void refreshTodos(cardId, true);
        void refreshTodoSegments(cardId);
      }
    }, 2500);
    return () => window.clearInterval(id);
  }, [streamingCards, refreshTodos, refreshTodoSegments]);

  const acknowledgeNewDeliverables = useCallback((taskId: string) => {
    clearPendingDeliveries(taskId);
    setTasks((current) => current.map((item) => {
      if (item.id !== taskId || !item.newDeliverables.length) return item;
      return {
        ...item,
        newDeliverables: [],
        // Keep generating if still streaming; otherwise dim the chest until next blob.
        deliveryState: item.deliveryState === "generating" ? "generating" : "none",
      };
    }));
  }, []);

  const openArtifact = useCallback((task: Task, fileName?: string, listMode?: "new" | "history") => {
    void ensureHistory(task.id);
    const hadNew = task.newDeliverables.length > 0;
    // Deliberate: opening the chest clears the gold highlight (no longer tied to "save to results library").
    if (hadNew) acknowledgeNewDeliverables(task.id);
    const mode = listMode
      ?? (fileName ? "history" : (hadNew ? "new" : "history"));
    // newDeliverables is now empty, so the "new" list would be empty; show this session's history instead (including the file just viewed).
    setArtifactListMode(hadNew && mode === "new" ? "history" : mode);
    setArtifactInitialFile(fileName);
    setArtifactTask(task);
  }, [acknowledgeNewDeliverables, ensureHistory]);

  const closeArtifact = useCallback(() => {
    setArtifactTask(null);
    setArtifactInitialFile(undefined);
  }, []);

  useEffect(() => {
    let cancelled = false;
    ;(async () => {
      setBootReady(false);
      setOpenModelsOnce(false);
      try {
        // Flat list: all user Sessions on this Gateway (exclude sessions created by a chat-platform channel).
        // Settings workspace/agent are create defaults only — do not refilter on switch.
        const [sessions, titles, summaries] = await Promise.all([
          listSessions(),
          listTitles(),
          listSummaries().catch(() => ({}) as Record<string, string>),
        ]);
        if (cancelled) return;
        const { preferred, openModels } = await hydrateAiForSessions(readStoredAiId());
        if (cancelled) return;
        setAiId(preferred?.id ?? null);
        setOpenModelsOnce(openModels);
        const mapped = sessions.map((s) => {
          const pending = pendingDeliveriesFor(s.id)
          return sessionToTask(s, titles[s.id] || t("app.newTaskDefault"), {
            ...(summaries[s.id] ? { summary: summaries[s.id] } : {}),
            ...(pending.length ? { newDeliverables: pending, deliveryState: "ready" } : {}),
          }, language)
        });
        // Gateway list is create-order (oldest first); reverse so newest Sessions sit on top.
        setTasks(mapped.reverse());
        historyLoadedRef.current = new Set(["overview"]);
        setMessages({ overview: [{ role: "agent", text: t("app.overviewWelcome") }] });
        setCurrentIndex(0);
      } catch (e) {
        if (!cancelled) {
          showToast(e instanceof Error ? e.message : t("app.toastConnectGatewayFailed"));
          setOpenModelsOnce(true);
        }
      } finally {
        if (!cancelled) setBootReady(true);
      }
    })();
    return () => {
      cancelled = true;
      for (const controller of Object.values(abortByCardRef.current)) controller.abort();
    };
  }, [showToast, t, language]);

  // Refresh landing: with history tasks open new task/chat directly; with none stay on the empty workspace.
  useEffect(() => {
    if (!bootReady || bootLandingRef.current) return;
    bootLandingRef.current = true;
    if (tasks.length > 0) {
      setMainView("new-task");
      setNewTaskReturnView("workspace");
      setSidebarPanel(null);
    }
  }, [bootReady, tasks.length]);

  // First-run guide: shown only for a fresh workspace with no historical tasks.
  const [loginGateNonce, setLoginGateNonce] = useState(0);
  const hubOpenRequest = useMemo(() => {
  // The login gate's request wins: it happens on the first screen, while hubOpenNonce is still 0
    if (loginGateNonce > 0) return { nonce: loginGateNonce, panel: "login" as const };
    return hubOpenNonce > 0 ? { nonce: hubOpenNonce, panel: "models" as const } : null;
  }, [hubOpenNonce, loginGateNonce]);

  /* Login hard gate.
   *
   * Probe the login state once at startup; when logged out, show the login window and make it impossible
   * to close: no "skip" exit, ✕ and backdrop clicks disabled, Esc ignored. Login is required: the desktop
   * default model's key comes from the cloud per login, so a logged-out AI subprocess gets an empty key and
   * any-llm fails locally with "No openai API key provided", an error unrelated to this product. Letting the
   * user in only moves the stop to the first chat, with a confusing message.
   *
   * When auth is unavailable (an old gateway, or PSI_AUTH_ENDPOINT explicitly cleared) it lets the user
   * through: the deployer turned login off and there is nothing to guard. A failed probe (Gateway
   * unreachable) also lets the user through: whether login is needed is unknown, and the unreachable
   * Gateway is reported elsewhere.
   *
   * While "checking", the first-run guide and the model-pool auto popup are held back so dialogs do not stack.
   */
  const [authGate, setAuthGate] = useState<"checking" | "open" | "passed">("checking");
  /** Mid-session free-model auth failure → centered re-login reminder. */
  const [authExpiredOpen, setAuthExpiredOpen] = useState(false);
  const authExpiredPromptingRef = useRef(false);
  /** Cloud free-model quota exhausted (402) → informational dialog. */
  const [quotaExceededOpen, setQuotaExceededOpen] = useState(false);
  /**
   * Recipients notice shown before a task's history goes somewhere the user has not approved.
   * One decision at a time, first come first served: a send on another card waits on
   * ``modelSwitchLockRef`` until the open one is settled, then re-checks on its own turn.
   * A send on a card that already has a decision pending is refused (the draft is kept).
   * Everything pending is settled as "cancel" on unmount or when its task is deleted, so no
   * turn is left hanging and nothing is sent.
   */
  const [modelSwitchActive, setModelSwitchActive] = useState<ModelSwitchRequest | null>(null);
  const modelSwitchActiveRef = useRef<ModelSwitchRequest | null>(null);
  const modelSwitchLockRef = useRef<{ held: boolean; waiters: Array<(open: boolean) => void> }>({
    held: false,
    waiters: [],
  });
  const modelSwitchClosedRef = useRef(false);
  /** Per card: bumped when its task is deleted. A send remembers the value it started with,
   *  so a delete cancels exactly the operations that were already running; sends that start
   *  afterwards (for example after a failed delete) are unaffected. */
  const modelSwitchEpochRef = useRef<Record<string, number>>({});
  const modelSwitchPendingRef = useRef<Set<string>>(new Set());

  const promptAuthExpiredIfNeeded = useCallback(async (message: string, currentAiId: string | null) => {
    if (!looksLikeAuthTokenFailure(message)) return false;
    if (authExpiredOpen || authExpiredPromptingRef.current) return true;
    authExpiredPromptingRef.current = true;
    try {
      let shouldOpen = false;
      try {
        const st = await getAuthStatus();
        if (st.available && !st.loggedIn) shouldOpen = true;
      } catch {
        // status probe failed — fall through to free-model check
      }
      if (!shouldOpen) {
        try {
          const ais = await listAis();
          const current = (currentAiId && ais.find((a) => a.id === currentAiId))
            || ais.find((a) => isPlaceholderAi(a))
            || null;
          if (current && isPlaceholderAi(current)) shouldOpen = true;
        } catch {
          // pool unreachable — still open if text clearly says no API key
          shouldOpen = looksLikeAuthTokenFailure(message);
        }
      }
      if (shouldOpen) setAuthExpiredOpen(true);
      return shouldOpen;
    } finally {
      authExpiredPromptingRef.current = false;
    }
  }, [authExpiredOpen]);

  const handleAuthExpiredRelogin = useCallback(async () => {
    setAuthExpiredOpen(false);
    // Clear stale local credential so HubLoginPanel shows the login form
    // (not the account panel) even when /auth/status still said loggedIn.
    try {
      await authLogout();
    } catch {
      // best-effort — still open the gate
    }
    notifyAuthChanged();
    setAuthGate("open");
    setLoginGateNonce((n) => n + 1);
  }, []);

  const recheckAuthGate = useCallback(async () => {
    try {
      const st = await getAuthStatus();
      if (st.available && !st.loggedIn) {
        setAuthGate("open");
        setLoginGateNonce((n) => n + 1); // make UserHub open the login panel
        return;
      }
    } catch {
      // As above: an unknown state lets the user through
    }
    setAuthGate("passed");
    /* Reset to zero when letting the user through. Otherwise hubOpenRequest always returns `panel: "login"`
       (that memo only checks `loginGateNonce > 0`), and the first-run guide's "configure" would open the login
       window instead of the model pool. */
    setLoginGateNonce(0);
  }, []);
  useEffect(() => {
    if (!bootReady) return;
    void recheckAuthGate();
  }, [bootReady, recheckAuthGate]);

  const firstRunEligibilityCheckedRef = useRef(false);
  const bootLandingRef = useRef(false);
  useEffect(() => {
    // Wait for the gate to settle: when logged out, show the login window first, not the guide spotlight over it
    if (!bootReady || authGate !== "passed" || firstRunEligibilityCheckedRef.current) return;
    firstRunEligibilityCheckedRef.current = true;
    if (tasks.length > 0) return;
    setIsFirstRunUser(true);
    setFirstRunSpotlightStep(1);
  }, [bootReady, authGate, tasks.length]);

  // Warm a few recent histories so sidebar → focus matches dialogue-bar snappiness.
  const historyWarmBootRef = useRef(false);
  useEffect(() => {
    if (!bootReady) {
      historyWarmBootRef.current = false;
      return;
    }
    if (historyWarmBootRef.current) return;
    historyWarmBootRef.current = true;
    for (const task of tasks.slice(0, 8)) {
      void ensureHistory(task.id);
    }
  }, [bootReady, ensureHistory, tasks]);

  const collapseChat = useCallback(() => {
    setChatExpanded(false);
    activeChatInputRef.current?.blur();
  }, []);

  const goTo = useCallback((index: number, animate = true, opts?: { keepExpanded?: boolean }) => {
    const next = Math.max(0, Math.min(index, cards.length - 1));
    const fromExpanded = chatExpanded;
    if (!opts?.keepExpanded) collapseChat();
    if (next === currentIndex) {
      setDragX(0);
      return;
    }
    if (transitionTimer.current) window.clearTimeout(transitionTimer.current);
    if (animate && !prefersReducedMotion()) {
      setCardTransition({
        from: currentIndex,
        direction: next > currentIndex ? "next" : "previous",
        token: Date.now(),
        fromExpanded,
      });
      transitionTimer.current = window.setTimeout(() => setCardTransition(null), 470);
    } else {
      setCardTransition(null);
    }
    setCurrentIndex(next);
    setDragX(0);
    const card = cards[next];
    if (card && card.id !== "overview") void ensureHistory(card.id);
  }, [cards, chatExpanded, collapseChat, currentIndex, ensureHistory]);

  /** Sidebar / search: switch Session only — do not reorder (MRU is sendMessage / create). */
  const selectTask = (task: Task) => {
    const index = tasks.findIndex((item) => item.id === task.id);
    if (index < 0) return;
    const next = cardIndexForTask(index);
    const fromNonWorkspace = mainView !== "workspace";
    setMainView("workspace");
    setSidebarOpen(false);
    setSearchOpen(false);
    setGlobalSearch("");
    // Never use card swipe exit/enter here — that dual-layer ~470ms path felt laggy.
    if (transitionTimer.current) window.clearTimeout(transitionTimer.current);
    setCardTransition(null);
    expandFocusGenRef.current += 1;

    const needsSwitch = next !== currentIndex;
    if (needsSwitch) {
      setCurrentIndex(next);
      setDragX(0);
    }
    void ensureHistory(task.id);

    if (chatExpanded) {
      // Already in focus: light content fade instead of swipe theater.
      if (needsSwitch && !prefersReducedMotion()) {
        setFocusSoftEnter(true);
        if (softEnterTimer.current) window.clearTimeout(softEnterTimer.current);
        softEnterTimer.current = window.setTimeout(() => setFocusSoftEnter(false), 320);
      }
      return;
    }

    if (!needsSwitch || prefersReducedMotion()) {
      setChatExpanded(true);
      return;
    }

    // From new-task/templates there is no visible card to morph from; expand
    // immediately so the intermediate collapsed card page never flashes.
    if (fromNonWorkspace) {
      setChatExpanded(true);
      return;
    }

    // Mount the target card collapsed first, then expand — same CSS morph as clicking the dialogue strip.
    const gen = expandFocusGenRef.current;
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        if (gen !== expandFocusGenRef.current) return;
        setChatExpanded(true);
      });
    });
  };

  /**
   * Shared inbox entry for overview metrics + sidebar topline.
   * Pending rows come from `pendingEntries` (one per waiting question); opening the panel rereads /sessions.
   */
  const openSignal = useCallback((kind: TaskSignalKind, opts?: { toggle?: boolean }) => {
    if (kind === "pending") void refreshAttentions();
    setSidebarOpen(true);
    setSidebarCollapsed(false);
    setSidebarPanel((current) => {
      if (opts?.toggle && current === kind) return null;
      return kind;
    });
  }, [refreshAttentions]);

  const goHome = useCallback(() => {
    setMainView("workspace");
    setSidebarPanel(null);
    setSidebarOpen(false);
    if (!SHOW_OVERVIEW_AND_TEMPLATES) {
      // No overview card — land on first task when any exist.
      if (tasks.length > 0) goTo(0);
      return;
    }
    goTo(0);
  }, [goTo, tasks.length]);

  const returnToPreviousView = useCallback(() => {
    if (mainView === "new-task" && newTaskReturnView === "templates" && SHOW_OVERVIEW_AND_TEMPLATES) {
      setMainView("templates");
      return;
    }
    if (newTaskReturnExpanded || (!SHOW_OVERVIEW_AND_TEMPLATES && tasks.length > 0)) {
      setMainView("workspace");
      setSidebarPanel(null);
      setSidebarOpen(false);
      setChatExpanded(true);
      return;
    }
    goHome();
  }, [goHome, mainView, newTaskReturnExpanded, newTaskReturnView, tasks.length]);

  // Keep card index in range after hide-overview or task deletes.
  useEffect(() => {
    if (cards.length === 0) return;
    if (currentIndex >= cards.length) setCurrentIndex(cards.length - 1);
  }, [cards.length, currentIndex]);

  // Drop stale pins after boot when the session list shrinks (delete / relocate).
  // Deliberate: prune only after bootReady; pruning while tasks=[] at cold start would clear the pinned list in localStorage.
  useEffect(() => {
    if (!bootReady) return;
    setPinnedTaskIds((current) => {
      const next = prunePinnedTaskIds(current, tasks.map((task) => task.id));
      if (next.length === current.length && next.every((id, i) => id === current[i])) return current;
      savePinnedTaskIds(window.localStorage, next);
      return next;
    });
  }, [bootReady, tasks]);

  const toggleTaskPin = useCallback((task: Task) => {
    setPinnedTaskIds((current) => {
      const next = togglePinnedTaskId(current, task.id);
      savePinnedTaskIds(window.localStorage, next);
      return next;
    });
  }, []);

  const deleteTask = useCallback(async (task: Task) => {
    const ok = window.confirm(t("app.confirmDeleteTask", { title: task.title }));
    if (!ok) return;

    if (streamingCards[task.id]) {
      abortByCardRef.current[task.id]?.abort();
      delete abortByCardRef.current[task.id];
      setStreamingCards((current) => {
        if (!current[task.id]) return current;
        const next = { ...current };
        delete next[task.id];
        return next;
      });
    }
    queuedSendsRef.current = { ...queuedSendsRef.current, [task.id]: null };
    delete deferredQueueFlushRef.current[task.id];
    // Cancels every send that is already running for this card (its epoch no longer matches),
    // and nothing that starts later.
    modelSwitchEpochRef.current[task.id] = (modelSwitchEpochRef.current[task.id] ?? 0) + 1;
    if (modelSwitchActiveRef.current?.cardId === task.id) settleModelSwitch("cancel");
    // The reconcile dialog belongs to its card: deleting the task closes it.
    setReconcile((current) => (current?.cardId === task.id ? null : current));

    try {
      await deleteSession(task.id);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      // 404: already gone on server — still clear local UI
      if (!/404|not found/i.test(msg)) {
        showToast(t("app.toastDeleteTaskFailed", { message: msg }));
        // The task is still there, so it can send again: sends that start from now on run
        // under the bumped epoch. The operations that were already running when the delete
        // began keep the epoch they started with, so they stay cancelled.
        return;
      }
    }

    clearPendingDeliveries(task.id);
    historyLoadedRef.current.delete(task.id);
    setTasks((current) => current.filter((item) => item.id !== task.id));
    setMessages((current) => {
      const next = { ...current };
      delete next[task.id];
      return next;
    });
    setChatDrafts((current) => {
      const next = { ...current };
      delete next[task.id];
      return next;
    });
    setChatAttachments((current) => {
      const next = { ...current };
      delete next[task.id];
      return next;
    });
    setUnresolvedAttachments((current) => {
      if (!(task.id in current)) return current;
      const next = { ...current };
      delete next[task.id];
      return next;
    });
    setQueuedSends((current) => {
      const next = { ...current };
      delete next[task.id];
      return next;
    });
    if (artifactTask?.id === task.id) closeArtifact();

    const deletedIndex = tasks.findIndex((item) => item.id === task.id);
    if (deletedIndex >= 0) {
      const deletedCard = cardIndexForTask(deletedIndex);
      if (currentIndex === deletedCard) {
        // Jump to the next history task; fall back to the previous one when the
        // deleted task was last; only then fall back to the empty card page.
        if (deletedIndex + 1 < tasks.length) {
          setCurrentIndex(cardIndexForTask(deletedIndex));
        } else if (deletedIndex - 1 >= 0) {
          setCurrentIndex(cardIndexForTask(deletedIndex - 1));
        } else {
          goHome();
        }
        setDragX(0);
        setCardTransition(null);
      } else if (currentIndex > deletedCard) {
        setCurrentIndex((i) => Math.max(0, i - 1));
      }
    }

    showToast(t("app.toastTaskDeleted", { title: task.shortTitle }));
  }, [artifactTask?.id, currentIndex, goHome, showToast, tasks, streamingCards]);

  const beginMigrateTask = useCallback((task: Task) => {
    if (streamingCards[task.id]) {
      showToast(t("app.toastMigrateBusy"));
      return;
    }
    setRelocatePick({ task, step: "workspace" });
  }, [showToast, streamingCards, t]);

  const applyRelocateLocally = useCallback((oldId: string, newTask: Task) => {
    const newId = newTask.id;
    remapPendingDeliveries(oldId, newId);
    if (historyLoadedRef.current.has(oldId)) {
      historyLoadedRef.current.delete(oldId);
      historyLoadedRef.current.add(newId);
    }
    setPinnedTaskIds((current) => {
      if (!current.includes(oldId)) return current;
      const next = current.map((id) => (id === oldId ? newId : id));
      savePinnedTaskIds(window.localStorage, next);
      return next;
    });
    const remapKey = <T,>(current: Record<string, T>): Record<string, T> => {
      if (!(oldId in current)) return current;
      const next = { ...current };
      next[newId] = next[oldId]!;
      delete next[oldId];
      return next;
    };
    setMessages((current) => remapKey(current));
    setChatDrafts((current) => remapKey(current));
    setChatAttachments((current) => remapKey(current));
    setQueuedSends((current) => remapKey(current));
    setTurnProgressLogs((current) => remapKey(current));
    setLiveThinkingByCard((current) => remapKey(current));
    setTodoSegmentsByTask((current) => remapKey(current));
    setTodoSegmentSelection((current) => remapKey(current));
    setStreamingCards((current) => remapKey(current));
    if (queuedSendsRef.current[oldId] !== undefined) {
      queuedSendsRef.current[newId] = queuedSendsRef.current[oldId] ?? null;
      delete queuedSendsRef.current[oldId];
    }
    if (deferredQueueFlushRef.current[oldId]) {
      deferredQueueFlushRef.current[newId] = deferredQueueFlushRef.current[oldId]!;
      delete deferredQueueFlushRef.current[oldId];
    }
    if (abortByCardRef.current[oldId]) {
      abortByCardRef.current[newId] = abortByCardRef.current[oldId]!;
      delete abortByCardRef.current[oldId];
    }
    setTasks((current) => current.map((item) => (item.id === oldId ? newTask : item)));
    if (artifactTask?.id === oldId) {
      setArtifactTask(newTask);
    }
  }, [artifactTask?.id]);

  const finishRelocate = useCallback(async (task: Task, destWorkspace: string, destAgent: string) => {
    setRelocatePick(null);
    try {
      const info = await relocateSession(task.id, {
        workspace: destWorkspace,
        ...(destAgent ? { agent: destAgent } : {}),
      });
      const projected = sessionToTask(info, task.title, {
        summary: task.summary,
        newDeliverables: task.newDeliverables,
        deliveryState: task.deliveryState,
        deliverables: task.deliverables,
        deliverablePaths: task.deliverablePaths,
      }, language);
      // Keep live progress/todos/status; only rebind id + workspace label.
      const newTask: Task = {
        ...task,
        id: projected.id,
        category: projected.category,
      };
      applyRelocateLocally(task.id, newTask);
      showToast(t("app.toastMigrated"));
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      showToast(t("app.toastMigrateFailed", { message: msg }));
    }
  }, [applyRelocateLocally, language, showToast, t]);

  const openNewTask = useCallback((draft?: string, category = t("app.freeTask"), returnView: MainView = "workspace") => {
    setNewTaskReturnExpanded(chatExpanded);
    collapseChat();
    // Keep an unsent draft when re-opening the page; explicit presets still replace it.
    if (draft !== undefined) {
      setNewTaskDraft(draft);
      setNewTaskCategory(category);
    }
    setNewTaskReturnView(returnView);
    setNewTaskSession((current) => current + 1);
    setMainView("new-task");
    setSidebarPanel(null);
    setSidebarOpen(false);
  }, [chatExpanded, collapseChat, t]);

  const openTemplates = useCallback(() => {
    if (!SHOW_OVERVIEW_AND_TEMPLATES) return;
    collapseChat();
    setTemplateSearchSeed("");
    setMainView("templates");
    setSidebarPanel(null);
    setSidebarOpen(false);
  }, [collapseChat]);

  const closeFirstRun = useCallback(() => {
    setFirstRunOpen(false);
  }, []);

  const skipFirstRunGuide = useCallback(() => {
    setFirstRunSpotlightStep(0);
    setFirstRunOpen(false);
    setIsFirstRunUser(false);
  }, []);

  const confirmFirstRunSpotlight = useCallback((step: 1 | 2 | 3 | 4) => {
    if (step < 4) {
      setFirstRunSpotlightStep((step + 1) as 2 | 3 | 4);
      return;
    }
    setFirstRunSpotlightStep(0);
    setFirstRunOpen(true);
  }, []);

  const maybeShowTaskStatusTip = useCallback(() => {
    if (!isFirstRunUser || taskStatusTipAcknowledgedRef.current) return;
    window.setTimeout(() => setTaskStatusTipVisible(true), 450);
  }, [isFirstRunUser]);

  const closeTaskStatusTip = useCallback(() => {
    taskStatusTipAcknowledgedRef.current = true;
    setTaskStatusTipVisible(false);
  }, []);

  const configureFirstRun = useCallback(() => {
    setFirstRunOpen(false);
    setHubOpenNonce((n) => n + 1);
    showToast(t("app.toastModelsOpened"));
  }, [showToast]);

  const startTaskFirstRun = useCallback(() => {
    setFirstRunOpen(false);
    openNewTask();
    showToast(t("app.toastComposerHint"));
  }, [openNewTask, showToast]);

  const applyStreamBodies = (cardId: string, seg: ContentSegments) => {
    const { interimText, text } = streamSegmentBodies(seg);
    setMessages((current) => {
      const list = [...(current[cardId] ?? [])];
      const last = list[list.length - 1];
      if (last?.role === "agent") {
        list[list.length - 1] = {
          ...last,
          text,
          ...(interimText.trim() ? { interimText } : { interimText: undefined }),
        };
      } else {
        list.push({
          role: "agent",
          text,
          ...(interimText.trim() ? { interimText } : {}),
        });
      }
      return { ...current, [cardId]: list };
    });
  };

  const isAbortError = (e: unknown) =>
    typeof e === "object" && e !== null && "name" in e && (e as { name: string }).name === "AbortError";

  /** Cursor-like stop: drop this turn's bubbles and put the draft back in the input.
   *
   * Deliberate: no immediate `refreshHistory` here. At Stop the Session is still abandoning the user row it
   * wrote early; reading back first would put that row back as a bubble, which `normalizeFailedTurns` then
   * marks failed, giving a draft in the input plus a red failed message above it. The title follows the
   * remaining local bubbles; the server-side strip is abandon's job, and the next open runs ensureHistory.
   */
  const discardOptimisticTurn = (cardId: string) => {
    let remaining: ChatMessage[] = [];
    setMessages((current) => {
      const list = [...(current[cardId] ?? [])];
      if (list.at(-1)?.role === "agent") list.pop();
      if (list.at(-1)?.role === "user") list.pop();
      remaining = list;
      return { ...current, [cardId]: list };
    });
    applyTitleFromChat(cardId, remaining, { emptyMeansDefault: true });
    // Allow a later ensureHistory to re-read after abandon has committed.
    historyLoadedRef.current.delete(cardId);
  };

  const restoreStoppedTurn = (
    cardId: string,
    text: string,
    files: Array<File | ChatFile>,
  ) => {
    discardOptimisticTurn(cardId);
    const fileNames = files.map((f) => f.name).join("、");
    const uploadOnly =
      files.length > 0 && (!text.trim() || text === `${t("app.uploadedPrefix")}${fileNames}`);
    setChatDrafts((current) => ({
      ...current,
      [cardId]: uploadOnly ? "" : text,
    }));
    setChatAttachments((current) => ({
      ...current,
      [cardId]: files.map((f) => (f instanceof File ? f : chatFileToFile(f))),
    }));
    queueMicrotask(() => activeChatInputRef.current?.focus());
  };

  const clearQueuedSend = (cardId: string) => {
    queuedSendsRef.current = { ...queuedSendsRef.current, [cardId]: null };
    setQueuedSends((current) => ({ ...current, [cardId]: null }));
  };

  const flushQueuedSend = (cardId: string, queued: QueuedSend) => {
    if (submitBlockedReason(cardId, unresolvedAttachmentsRef.current)) {
      // Never auto-send past an unresolved attachment, and never lose the follow-up:
      // hand it back to the composer next to whatever the retry restored there.
      setChatDrafts((current) => ({
        ...current,
        [cardId]: [current[cardId], queued.text].filter((part) => part?.trim()).join("\n"),
      }));
      setChatAttachments((current) => ({
        ...current,
        [cardId]: [...(current[cardId] ?? []), ...queued.files],
      }));
      showToast(t("chat.attachmentUnresolved.blocked"));
      return;
    }
    void sendMessageRef.current(queued.text, cardId, queued.files, {
      bypassSuppress: true,
    });
  };

  const enqueueFollowUp = (cardId: string, text: string, files: File[]) => {
    const blocked = submitBlockedReason(cardId, unresolvedAttachmentsRef.current);
    if (blocked) {
      showToast(t(blocked));
      return;
    }
    const next = buildQueuedSend(text, files, t("app.uploadedPrefix"));
    if (!next) return;
    // During success→refreshHistory hold, chip may already be cleared and the real
    // payload lives in deferredQueueFlushRef. Replace that target — do not delete it
    // (deleting would strand the follow-up when busy finally clears).
    if (deferredQueueFlushRef.current[cardId]) {
      deferredQueueFlushRef.current[cardId] = next;
    }
    queuedSendsRef.current = { ...queuedSendsRef.current, [cardId]: next };
    setQueuedSends((current) => ({ ...current, [cardId]: next }));
    setChatDrafts((current) => ({ ...current, [cardId]: "" }));
    setChatAttachments((current) => ({ ...current, [cardId]: [] }));
  };

  const cancelQueuedSend = (cardId: string) => {
    const queued =
      queuedSendsRef.current[cardId] ?? deferredQueueFlushRef.current[cardId] ?? null;
    if (!queued) return;
    clearQueuedSend(cardId);
    delete deferredQueueFlushRef.current[cardId];
    setChatDrafts((current) => ({ ...current, [cardId]: queued.text }));
    setChatAttachments((current) => ({ ...current, [cardId]: [...queued.files] }));
    queueMicrotask(() => activeChatInputRef.current?.focus());
  };

  const acquireModelSwitchLock = (): Promise<boolean> => {
    if (modelSwitchClosedRef.current) return Promise.resolve(false);
    const lock = modelSwitchLockRef.current;
    if (!lock.held) {
      lock.held = true;
      return Promise.resolve(true);
    }
    return new Promise<boolean>((resolve) => lock.waiters.push(resolve));
  };

  const releaseModelSwitchLock = () => {
    const lock = modelSwitchLockRef.current;
    const next = lock.waiters.shift();
    if (next) next(true);
    else lock.held = false;
  };

  const askModelSwitch = (cardId: string, plan: ModelSwitchPlan, stale: boolean, epoch: number) =>
    new Promise<ModelSwitchChoice>((resolve) => {
      if (modelSwitchClosedRef.current || (modelSwitchEpochRef.current[cardId] ?? 0) !== epoch) {
        resolve("cancel");
        return;
      }
      const request: ModelSwitchRequest = { cardId, plan, stale, resolve };
      modelSwitchActiveRef.current = request;
      setModelSwitchActive(request);
    });

  const settleModelSwitch = (choice: ModelSwitchChoice) => {
    const active = modelSwitchActiveRef.current;
    if (!active) return;
    modelSwitchActiveRef.current = null;
    setModelSwitchActive(null);
    active.resolve(choice);
  };

  /** The turn did not happen: no bubble is deleted (on regenerate the user bubble predates it). */
  const markTurnNotSent = (cardId: string) => {
    setMessages((current) => {
      const list = [...(current[cardId] ?? [])];
      for (let i = list.length - 1; i >= 0; i--) {
        if (list[i]?.role === "agent" && !(list[i]?.text || "").trim()) {
          list.splice(i, 1);
          break;
        }
      }
      for (let i = list.length - 1; i >= 0; i--) {
        if (list[i]?.role === "user") {
          list[i] = { ...list[i]!, failed: true, failedReason: "error" };
          break;
        }
      }
      return { ...current, [cardId]: list };
    });
  };

  const blockedToast = (reason: BlockedReason): string => {
    if (reason === "no-target") return t("app.toastNoAi");
    if (reason === "router-gone") return t("modelSwitch.blockedRouterGone");
    return t("modelSwitch.blockedLookup");
  };

  /**
   * Decide whether this turn may be sent, and to which model. The destination is previewed
   * by the Gateway, shown, and then applied **exactly as previewed**; if the pool or the
   * Gateway no longer match what the user saw, the notice is shown again. A failed lookup
   * never falls back to "just send" when a re-bind is pending.
   *
   * ``send: false`` = the turn was cancelled, blocked, handed to a clean-start task, or the
   * workbench closed. The bubbles are already marked as not sent.
   */
  const gateModelSwitch = async (
    cardId: string,
    sess: SessionInfo,
    resend: { text: string; files: Array<File | ChatFile>; titleSource?: string },
    /** The epoch the whole turn started under (see ``runChatTurn``). */
    epoch: number,
  ): Promise<{ send: boolean; selectAi: AiInfo | null; guard: RecipientsGuard }> => {
    const stop = { send: false, selectAi: null, guard: {} as RecipientsGuard };
    const cancelled = () => modelSwitchClosedRef.current || (modelSwitchEpochRef.current[cardId] ?? 0) !== epoch;
    if (!(await acquireModelSwitchLock())) {
      markTurnNotSent(cardId);
      return stop;
    }
    try {
      for (let attempt = 0; attempt < MODEL_SWITCH_MAX_ATTEMPTS; attempt++) {
        if (cancelled()) {
          markTurnNotSent(cardId);
          return stop;
        }
        const check = await checkModelSwitch(sess);
        // Re-check after every await: the workbench may have closed or the task been
        // deleted while the lookup was in flight, and nothing may be sent or opened then.
        if (cancelled()) {
          markTurnNotSent(cardId);
          return stop;
        }
        if (check.kind === "blocked") {
          showToast(blockedToast(check.reason));
          if (check.reason === "no-target") setOpenModelsOnce(true);
          markTurnNotSent(cardId);
          return stop;
        }
        if (check.kind === "ok") {
          const bound = sess.backend_type === "router" ? null : await resolveBoundAi(sess.backend_id || sess.ai_id);
          if (cancelled()) {
            markTurnNotSent(cardId);
            return stop;
          }
          if (sess.backend_type !== "router" && !bound) {
            showToast(t("app.toastNoAi"));
            setOpenModelsOnce(true);
            markTurnNotSent(cardId);
            return stop;
          }
          return { send: true, selectAi: bound, guard: check.guard };
        }
        const { plan } = check;
        let choice: ModelSwitchChoice = "continue";
        if (check.needsConfirm) choice = await askModelSwitch(cardId, plan, attempt > 0, epoch);
        if (choice === "cancel" || cancelled()) {
          markTurnNotSent(cardId);
          return stop;
        }
        if (choice === "fresh") {
          const verified = await verifyFreshTarget(plan);
          if (cancelled()) {
            markTurnNotSent(cardId);
            return stop;
          }
          if (!verified) continue;
          markTurnNotSent(cardId);
          try {
            // New task on exactly the previewed destination, same workspace and agent pack as
            // this one; this task is left as it is. The first send carries the revision that
            // was verified for the new session.
            const created = await createTask(
              resend.text.trim() || resend.titleSource || "",
              t("app.freeTask"),
              resend.files.map((f) => (f instanceof File ? f : chatFileToFile(f))),
              { workspace: sess.workspace, agent: sess.agent, backend: verified, plan },
            );
            viewCreatedTask(created);
          } catch {
            // createTask already toasted
          }
          return stop;
        }
        const applied = await applyApprovedSwitch(plan);
        if (applied.status === "applied") {
          const boundId = plan.target.rebindId || (plan.target.backend.type === "ai" ? plan.target.backend.id : "");
          const ai = boundId ? await resolveBoundAi(boundId) : null;
          return { send: !cancelled(), selectAi: ai, guard: applied.guard };
        }
      }
      showToast(t("modelSwitch.stale"));
      markTurnNotSent(cardId);
      return stop;
    } finally {
      releaseModelSwitchLock();
    }
  };

  useEffect(() => {
    modelSwitchClosedRef.current = false;
    const lock = modelSwitchLockRef.current;
    return () => {
      modelSwitchClosedRef.current = true;
      settleModelSwitch("cancel");
      for (const waiter of lock.waiters.splice(0)) waiter(false);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * A clean-start send was refused (409 recipients_changed): the receivers moved after the user
   * confirmed. Show what the Gateway now says and require a fresh confirmation; only an explicit
   * Continue returns a guard that approves exactly that revision. Never the ordinary gate, which
   * would adopt the current set of a history-less session without asking.
   */
  const confirmFreshStartAgain = async (
    cardId: string,
    refusal: RecipientsChangedError,
    epoch: number,
  ): Promise<{ send: boolean; selectAi: AiInfo | null; guard: RecipientsGuard }> => {
    const none = { send: false, selectAi: null, guard: {} as RecipientsGuard };
    if (!(await acquireModelSwitchLock())) return none;
    try {
      modelSwitchPendingRef.current.add(cardId);
      const plan: ModelSwitchPlan = {
        sessionId: cardId,
        reason: "fresh-changed",
        current: [],
        next: refusal.recipients,
        historyMessages: 0,
        target: {
          backend: { type: "ai", id: "" },
          upstream: "",
          rebindId: "",
          fingerprint: "",
          revision: refusal.revision,
          create: false,
        },
      };
      const choice = await askModelSwitch(cardId, plan, true, epoch);
      if (choice !== "continue" || modelSwitchClosedRef.current || (modelSwitchEpochRef.current[cardId] ?? 0) !== epoch) {
        markTurnNotSent(cardId);
        return none;
      }
      // Approve exactly the revision the user was just shown, nothing the retry looks up itself.
      return { send: true, selectAi: null, guard: { approve: refusal.revision } };
    } finally {
      modelSwitchPendingRef.current.delete(cardId);
      releaseModelSwitchLock();
    }
  };

  /** Stream one turn; caller must already append user + empty agent (or replace agent stub). */
  const runChatTurn = async (
    cardId: string,
    text: string,
    files: Array<File | ChatFile> = [],
    titleSource?: string,
    /** Verified for a brand-new clean-start session: the first send uses exactly this guard. */
    firstGuard?: RecipientsGuard,
  ) => {
    // Neither a free switch nor deleting a model cascades to Sessions; with the old ai_id gone, rebind the old id
    // with the current model settings, but only after the user has seen and confirmed the recipient (gateModelSwitch).
    // One operation = one epoch: taken here, before the first await, and used by every check,
    // dialog and send below, so a delete that begins at any point cancels all of them.
    const turnEpoch = modelSwitchEpochRef.current[cardId] ?? 0;
    const turnCancelled = () => modelSwitchClosedRef.current || (modelSwitchEpochRef.current[cardId] ?? 0) !== turnEpoch;
    const gateOnce = async () => {
      modelSwitchPendingRef.current.add(cardId);
      try {
        const sessions = await listSessions();
        const sess = sessions.find((s) => s.id === cardId);
        if (!sess) throw new Error("session not found");
        return await gateModelSwitch(cardId, sess, { text, files, titleSource }, turnEpoch);
      } finally {
        modelSwitchPendingRef.current.delete(cardId);
      }
    };
    let guard: RecipientsGuard = {};
    try {
      if (firstGuard) {
        // A clean-start session was just verified against the preview the user approved:
        // send with exactly that revision. No second lookup decides the first send. The
        // workbench may have closed (or the task been deleted) while that verification was
        // in flight, so it is checked again here, right before the stream starts.
        if (turnCancelled()) {
          markTurnNotSent(cardId);
          return;
        }
        guard = firstGuard;
      } else {
        const gate = await gateOnce();
        if (!gate.send || turnCancelled()) return;
        guard = gate.guard;
        if (gate.selectAi) {
          setAiId(gate.selectAi.id);
          writeStoredAiId(gate.selectAi.id);
        }
      }
    } catch (e) {
      showToast(describeConnectionError(e) || t("app.toastModelUnavailable"));
      setOpenModelsOnce(true);
      markTurnNotSent(cardId);
      return;
    }

    abortByCardRef.current[cardId]?.abort();
    const controller = new AbortController();
    abortByCardRef.current[cardId] = controller;
    const epoch = (streamEpochByCardRef.current[cardId] ?? 0) + 1;
    streamEpochByCardRef.current[cardId] = epoch;
    const live = () => epoch === streamEpochByCardRef.current[cardId] && !controller.signal.aborted;

    setStreamingCards((current) => ({ ...current, [cardId]: true }));
    setTurnProgressLogs((current) => ({ ...current, [cardId]: progressLogStart(language) }));
    turnReasoningByCardRef.current[cardId] = "";
    turnToolsByCardRef.current[cardId] = [];
    turnContentSegByCardRef.current[cardId] = contentSegmentsStart();
    setLiveThinkingByCard((current) => ({ ...current, [cardId]: "" }));
    setTodoSegmentSelection((current) => ({ ...current, [cardId]: "live" }));
    const userVisible = titleSource ?? (text.trim() || t("app.attachment"));
    const turnStartedAt = Date.now();
    let turnOk = false;
    let wasAborted = false;
    let assistantFull = "";
    let authExpiredTurn = false;
    let quotaExceededTurn = false;
    // Enter advance phase for this turn (layer-1); todos refine the middle label.
    setTasks((current) =>
      current.map((task) =>
        (task.id === cardId
          ? withTodoProgress(task, task.todoItems ?? [], { streaming: true, turnSettled: false }, language)
          : task),
      ),
    );

    const streamHandlers: StreamHandlers = {
          onApproval: (request) => {
            if (!live()) return;
            setApprovals((current) => [...current, { cardId, request }]);
          },
          onText: (delta) => {
            // Quota marker is turned into a dialog + fixed bubble below; never
            // let it flash through as assistant text first.
            if (!live() || isQuotaMarker(delta)) return;
            turnContentSegByCardRef.current[cardId] = appendContentSegment(
              turnContentSegByCardRef.current[cardId],
              delta,
            );
            applyStreamBodies(cardId, turnContentSegByCardRef.current[cardId]);
          },
          onBlob: (name, data, path) => {
            if (!live()) return;
            addPendingDeliveries(cardId, [name]);
            setTasks((current) =>
              current.map((task) =>
                (task.id === cardId
                  ? withDeliverables(task, [name], {
                      streaming: true,
                      paths: path ? { [name]: path } : undefined,
                    }, language)
                  : task),
              ),
            );
            setMessages((current) => {
              const list = [...(current[cardId] ?? [])];
              const last = list[list.length - 1];
              if (last?.role === "agent") {
                list[list.length - 1] = {
                  ...last,
                  files: [...(last.files ?? []), { name, data, ...(path ? { path } : {}) }],
                };
              }
              return { ...current, [cardId]: list };
            });
          },
          onReasoning: (delta, kind) => {
            if (!live()) return;
            if (kind === "tool_call") {
              turnContentSegByCardRef.current[cardId] = sealContentBeforeTools(
                turnContentSegByCardRef.current[cardId],
              );
              applyStreamBodies(cardId, turnContentSegByCardRef.current[cardId]);
            }
            if (delta) turnReasoningByCardRef.current[cardId] += delta;
            if (
              delta
              && kind !== "tool_call"
              && kind !== "tool_result"
            ) {
              setLiveThinkingByCard((current) => ({
                ...current,
                [cardId]: (current[cardId] ?? "") + delta,
              }));
            }
            setTurnProgressLogs((prev) => {
              const next = applyProgressEvent(prev[cardId] ?? progressLogStart(language), kind, delta, language);
              turnToolsByCardRef.current[cardId] = next.lines;
              return { ...prev, [cardId]: next };
            });
          },
    };

    try {
      let streamed: { text: string; blobs: ChatFile[] } | null = null;
      // The Gateway checks the receivers in the same request that would forward the turn.
      // 409 ``recipients_changed`` = they are not what was approved (or not what we expected),
      // nothing was sent: ask again and retry, never approve from the stale retry itself.
      for (let attempt = 0; attempt < MODEL_SWITCH_MAX_ATTEMPTS; attempt++) {
        try {
          streamed = await streamSessionChat(cardId, text, files, controller.signal, streamHandlers, guard);
          break;
        } catch (e) {
          if (!(e instanceof RecipientsChangedError)) throw e;
          if (controller.signal.aborted || turnCancelled()) throw e;
          // A clean-start session has no history, so the ordinary gate would "approve" whatever
          // it is live now without asking. A 409 there means the receivers moved after the
          // user's confirmation, so ask again with what the Gateway says they are now.
          const again = firstGuard ? await confirmFreshStartAgain(cardId, e, turnEpoch) : await gateOnce();
          if (!again.send || turnCancelled() || controller.signal.aborted) {
            // The notice was cancelled (or the workbench closed): the turn did not happen.
            streamed = null;
            break;
          }
          guard = again.guard;
          if (again.selectAi) {
            setAiId(again.selectAi.id);
            writeStoredAiId(again.selectAi.id);
          }
        }
      }
      if (!streamed) {
        wasAborted = true; // not sent: skip the success path; bubbles were marked by the gate
        return;
      }
      const { text: full, blobs } = streamed;
      // Some browsers end the body with done instead of throwing AbortError.
      if (!live() || controller.signal.aborted) {
        wasAborted = true;
        if (epoch === streamEpochByCardRef.current[cardId]) {
          // Queued follow-up wins over restoring the aborted draft into the composer.
          if (queuedSendsRef.current[cardId]) discardOptimisticTurn(cardId);
          else restoreStoppedTurn(cardId, text, files);
        }
        return;
      }
      turnOk = true;
      assistantFull = settleContentSegments(turnContentSegByCardRef.current[cardId]).finalText || full.trim();
      const hasBlob = blobs.length > 0;
      // Upstream auth failure often arrives as assistant text (HTTP 200 SSE),
      // not as a thrown error — detect and open re-login modal.
      const authProbeText = assistantFull || full.trim();
      if (authProbeText && await promptAuthExpiredIfNeeded(authProbeText, aiId)) {
        turnOk = false;
        authExpiredTurn = true;
        turnContentSegByCardRef.current[cardId] = contentSegmentsStart();
        setMessages((current) => {
          const list = [...(current[cardId] ?? [])];
          const last = list[list.length - 1];
          if (last?.role === "agent") {
            list[list.length - 1] = {
              ...last,
              text: t("auth.expiredTitle"),
              interimText: undefined,
            };
          }
          for (let i = list.length - 1; i >= 0; i--) {
            if (list[i]?.role === "user") {
              list[i] = { ...list[i]!, failed: true, failedReason: "error" };
              break;
            }
          }
          return { ...current, [cardId]: list };
        });
      } else if (authProbeText && isQuotaMarker(authProbeText)) {
        // Cloud free quota exhausted, surfaced as assistant text (HTTP 200 SSE).
        // Only the AI layer's marker counts here: a model that merely *mentions*
        // ``free_quota_exceeded`` in a normal reply must not open the dialog.
        turnOk = false;
        quotaExceededTurn = true;
        setQuotaExceededOpen(true);
        turnContentSegByCardRef.current[cardId] = contentSegmentsStart();
        setMessages((current) => {
          const list = [...(current[cardId] ?? [])];
          const last = list[list.length - 1];
          if (last?.role === "agent") {
            list[list.length - 1] = {
              ...last,
              text: t("quota.exceededTitle"),
              interimText: undefined,
            };
          }
          for (let i = list.length - 1; i >= 0; i--) {
            if (list[i]?.role === "user") {
              list[i] = { ...list[i]!, failed: true, failedReason: "error" };
              break;
            }
          }
          return { ...current, [cardId]: list };
        });
      } else if (!full.trim() && !hasBlob && !assistantFull) {
        // No displayable reply — mark orphan user failed (same as history normalize).
        // Stop/abort must never land here (handled above); this is network/empty completion only.
        turnOk = false;
        setMessages((current) => {
          const list = [...(current[cardId] ?? [])];
          const last = list[list.length - 1];
          if (last?.role === "agent" && !last.text.trim() && !(last.files?.length)) {
            list.pop();
          }
          for (let i = list.length - 1; i >= 0; i--) {
            if (list[i]?.role === "user") {
              list[i] = { ...list[i]!, failed: true, failedReason: "incomplete" };
              break;
            }
          }
          return { ...current, [cardId]: list };
        });
      }
      if (blobs.length) {
        const paths = Object.fromEntries(
          blobs.filter((b) => b.path?.trim()).map((b) => [b.name, b.path!.trim()]),
        );
        setTasks((current) =>
          current.map((task) =>
            (task.id === cardId
              ? withDeliverables(task, blobs.map((b) => b.name), {
                  streaming: false,
                  paths: Object.keys(paths).length ? paths : undefined,
                }, language)
              : task),
          ),
        );
      }
    } catch (e) {
      if (isAbortError(e) || controller.signal.aborted) {
        wasAborted = true;
        if (epoch === streamEpochByCardRef.current[cardId]) {
          if (queuedSendsRef.current[cardId]) discardOptimisticTurn(cardId);
          else restoreStoppedTurn(cardId, text, files);
        }
        return;
      }
      if (epoch !== streamEpochByCardRef.current[cardId]) return;
      const err = describeConnectionError(e);
      // Auth failure wins over quota: a logged-out user must see the
      // re-login prompt, not a quota notice.
      const authExpired = await promptAuthExpiredIfNeeded(err, aiId);
      const quotaExceeded = !authExpired && looksLikeFreeQuotaExceeded(err);
      if (authExpired) {
        authExpiredTurn = true;
        turnContentSegByCardRef.current[cardId] = contentSegmentsStart();
      } else if (quotaExceeded) {
        quotaExceededTurn = true;
        setQuotaExceededOpen(true);
        turnContentSegByCardRef.current[cardId] = contentSegmentsStart();
      }
      setMessages((current) => {
        const list = [...(current[cardId] ?? [])];
        for (let i = list.length - 1; i >= 0; i--) {
          if (list[i]?.role === "user") {
            list[i] = { ...list[i]!, failed: true, failedReason: "error" };
            break;
          }
        }
        const last = list[list.length - 1];
        const display = authExpired
          ? t("auth.expiredTitle")
          : quotaExceeded
            ? t("quota.exceededTitle")
            : `${t("app.errorPrefix")}${err}`;
        if (last?.role === "agent") {
          list[list.length - 1] = {
            ...last,
            text: authExpired || quotaExceeded ? display : (last.text || display),
            interimText: undefined,
          };
        } else {
          list.push({ role: "agent", text: display });
        }
        return { ...current, [cardId]: list };
      });
      if (!authExpired && !quotaExceeded) showToast(err);
    } finally {
      // The Session withdraws an unanswered request when the turn ends.
      setApprovals((current) => current.filter((item) => item.cardId !== cardId));
      if (epoch === streamEpochByCardRef.current[cardId]) {
        const reasoningRaw = (turnReasoningByCardRef.current[cardId] ?? "").trim();
        const tools = [...(turnToolsByCardRef.current[cardId] ?? [])];
        const { finalText } = settleContentSegments(turnContentSegByCardRef.current[cardId]);
        // Settle: drop temporary step bubble; keep only the last segment as body.
        if (!controller.signal.aborted) {
          const thinkingMs = Math.max(0, Date.now() - turnStartedAt);
          const settledAt = new Date().toISOString();
          setMessages((current) => {
            const list = [...(current[cardId] ?? [])];
            const last = list[list.length - 1];
            if (last?.role === "agent") {
              list[list.length - 1] = {
                ...last,
                // Auth-expired / quota paths already wrote a human title; do not
                // let the error text overwrite it in this finally settle.
                text: authExpiredTurn
                  ? t("auth.expiredTitle")
                  : quotaExceededTurn
                    ? t("quota.exceededTitle")
                    : (finalText || last.text),
                interimText: undefined,
                createdAt: settledAt,
                thinkingMs,
                ...(reasoningRaw && !authExpiredTurn && !quotaExceededTurn ? { reasoning: reasoningRaw } : {}),
                ...(tools.length && !authExpiredTurn && !quotaExceededTurn ? { tools } : {}),
              };
              return { ...current, [cardId]: list };
            }
            return current;
          });
        }
        delete turnReasoningByCardRef.current[cardId];
        delete turnToolsByCardRef.current[cardId];
        delete turnContentSegByCardRef.current[cardId];
        if (abortByCardRef.current[cardId] === controller) delete abortByCardRef.current[cardId];

        const queued = queuedSendsRef.current[cardId] ?? null;
        // Hold busy UI across refreshHistory→flush so the user cannot sneak a manual
        // send that bumps epoch and silently drops the deferred follow-up.
        const holdBusyForDeferred = Boolean(queued && turnOk && !wasAborted);

        if (!holdBusyForDeferred) {
          setStreamingCards((current) => {
            if (!current[cardId]) return current;
            const next = { ...current };
            delete next[cardId];
            return next;
          });
          setTurnProgressLogs((current) => {
            if (!(cardId in current)) return current;
            const next = { ...current };
            delete next[cardId];
            return next;
          });
          setLiveThinkingByCard((current) => {
            if (!(cardId in current)) return current;
            const next = { ...current };
            delete next[cardId];
            return next;
          });
        }

        if (queued) {
          clearQueuedSend(cardId);
          if (wasAborted) {
            // Stop: user wants the next line out now — do not wait on history.
            queueMicrotask(() => flushQueuedSend(cardId, queued));
          } else if (turnOk) {
            // Success: hide chip, send only after refreshHistory (see async IIFE).
            deferredQueueFlushRef.current[cardId] = queued;
          } else {
            // Auth/network/empty failure: put follow-up back in the composer.
            // Deliberate: no automatic back-to-back send, so a login/model 401 cannot consume the queue twice.
            setChatDrafts((current) => ({ ...current, [cardId]: queued.text }));
            setChatAttachments((current) => ({
              ...current,
              [cardId]: [...queued.files],
            }));
            showToast(t("app.queuedSendHeld"));
            queueMicrotask(() => activeChatInputRef.current?.focus());
          }
        }
      }
      void (async () => {
        const todosAfter = await refreshTodos(cardId, false);
        await refreshTodoSegments(cardId);
        if (epoch !== streamEpochByCardRef.current[cardId]) {
          const dropped = deferredQueueFlushRef.current[cardId];
          if (dropped) {
            delete deferredQueueFlushRef.current[cardId];
            setChatDrafts((current) => ({ ...current, [cardId]: dropped.text }));
            setChatAttachments((current) => ({
              ...current,
              [cardId]: [...dropped.files],
            }));
            showToast(t("app.queuedSendHeld"));
          }
          setStreamingCards((current) => {
            if (!current[cardId]) return current;
            const next = { ...current };
            delete next[cardId];
            return next;
          });
          return;
        }
        if (!turnOk) {
          historyLoadedRef.current.delete(cardId);
          delete deferredQueueFlushRef.current[cardId];
          return;
        }
        setTasks((current) =>
          current.map((task) => (task.id === cardId ? withCompletedTurn(task, undefined, language) : task)),
        );
        refreshTaskSummary(cardId, userVisible, assistantFull);
        // Soft A: do not rewrite disk; hint if Agent left in_progress after reply.
        const stuck = (todosAfter ?? []).filter((t) => t.status === "in_progress");
        if (stuck.length > 0) {
          showToast(
            t("app.stillInProgress", { count: stuck.length }),
            4200,
          );
        }
        // Title from local bubbles first (first user), then /history for sends + authority.
        let localChat: ChatMessage[] = [];
        setMessages((current) => {
          localChat = current[cardId] ?? [];
          return current;
        });
        applyTitleFromChat(cardId, localChat);
        await refreshHistory(cardId);
        await refreshAttentions();
        if (epoch !== streamEpochByCardRef.current[cardId]) {
          const dropped = deferredQueueFlushRef.current[cardId];
          if (dropped) {
            delete deferredQueueFlushRef.current[cardId];
            setChatDrafts((current) => ({ ...current, [cardId]: dropped.text }));
            setChatAttachments((current) => ({
              ...current,
              [cardId]: [...dropped.files],
            }));
            showToast(t("app.queuedSendHeld"));
          }
          setStreamingCards((current) => {
            if (!current[cardId]) return current;
            const next = { ...current };
            delete next[cardId];
            return next;
          });
          return;
        }
        const deferred = deferredQueueFlushRef.current[cardId];
        delete deferredQueueFlushRef.current[cardId];
        // Chip may have been re-queued during hold; prefer live chip, else deferred.
        const liveChip = queuedSendsRef.current[cardId];
        const toFlush = liveChip ?? deferred ?? null;
        if (liveChip) clearQueuedSend(cardId);
        // Release busy before flush so the next runChatTurn owns streamingCards.
        setStreamingCards((current) => {
          if (!current[cardId]) return current;
          const next = { ...current };
          delete next[cardId];
          return next;
        });
        setTurnProgressLogs((current) => {
          if (!(cardId in current)) return current;
          const next = { ...current };
          delete next[cardId];
          return next;
        });
        setLiveThinkingByCard((current) => {
          if (!(cardId in current)) return current;
          const next = { ...current };
          delete next[cardId];
          return next;
        });
        if (toFlush) flushQueuedSend(cardId, toFlush);
      })();
    }
  };

  const stopChat = useCallback((cardId: string) => {
    // Same pointer gesture must not land on the Send button that replaces Stop
    // after the card's busy state clears — especially once we restore the draft text.
    suppressSubmitUntilByCardRef.current[cardId] = Date.now() + 400;
    abortByCardRef.current[cardId]?.abort();
  }, []);

  const sendMessage = async (
    text: string,
    cardId = currentCard.id,
    files: File[] = [],
    opts?: { bypassSuppress?: boolean },
  ) => {
    if (!opts?.bypassSuppress && Date.now() < (suppressSubmitUntilByCardRef.current[cardId] ?? 0)) {
      return;
    }
    const blocked = submitBlockedReason(cardId, unresolvedAttachmentsRef.current);
    if (blocked) {
      showToast(t(blocked));
      return;
    }
    const clean = text.trim();
    const pendingFiles = files.length ? files : (chatAttachments[cardId] ?? []);
    if (!clean && !pendingFiles.length) return;
    if (modelSwitchPendingRef.current.has(cardId)) {
      // One decision per card: the draft stays where it is until the notice is answered.
      showToast(t("modelSwitch.pending"));
      return;
    }
    const userVisible = clean || `${t("app.uploadedPrefix")}${pendingFiles.map((file) => file.name).join("、")}`;
    if (cardId === "overview") {
      setMessages((current) => ({
        ...current,
        overview: [
          ...(current.overview ?? []),
          { role: "user", text: userVisible },
          { role: "agent", text: t("app.overviewNotChattable") },
        ],
      }));
      setChatDrafts((current) => ({ ...current, overview: "" }));
      setChatAttachments((current) => ({ ...current, overview: [] }));
      return;
    }

    const storedFiles = pendingFiles.length ? await filesToChatFiles(pendingFiles) : [];
    const stampedAt = new Date().toISOString();
    let nextChat: ChatMessage[] = [];
    setMessages((current) => {
      nextChat = [
        ...(current[cardId] ?? []),
        {
          role: "user",
          text: userVisible,
          files: storedFiles.length ? storedFiles : undefined,
          createdAt: stampedAt,
        },
        { role: "agent", text: "" },
      ];
      return { ...current, [cardId]: nextChat };
    });
    // First user bubble → title immediately (covers cards still stuck at "new task").
    applyTitleFromChat(cardId, nextChat);
    bumpTaskToTop(cardId);
    setChatDrafts((current) => ({ ...current, [cardId]: "" }));
    setChatAttachments((current) => ({ ...current, [cardId]: [] }));
    await runChatTurn(cardId, clean, pendingFiles, userVisible);
  };
  sendMessageRef.current = sendMessage;

  const setMessageFeedback = (cardId: string, index: number, kind: Exclude<MessageFeedback, "">) => {
    setMessages((current) => {
      const list = [...(current[cardId] ?? [])];
      const msg = list[index];
      if (!msg || msg.role !== "agent") return current;
      list[index] = { ...msg, feedback: msg.feedback === kind ? "" : kind };
      return { ...current, [cardId]: list };
    });
  };

  const regenerateAgentMessage = async (cardId: string, agentIndex: number) => {
    if (streamingCards[cardId] || cardId === "overview") return;
    if (modelSwitchPendingRef.current.has(cardId)) {
      showToast(t("modelSwitch.pending"));
      return;
    }
    const list = messages[cardId] ?? [];
    const agent = list[agentIndex];
    if (!agent || agent.role !== "agent") return;
    // Regenerate only the last assistant message: `runChatTurn` updates the last agent entry, so a middle one would erase the latest turn.
    for (let i = list.length - 1; i > agentIndex; i--) {
      if (list[i]?.role === "agent") return;
    }
    let userIndex = -1;
    for (let i = agentIndex - 1; i >= 0; i--) {
      if (list[i]?.role === "user") {
        userIndex = i;
        break;
      }
    }
    if (userIndex < 0) return;
    const userMsg = list[userIndex]!;
    const text = userMsg.text;
    const files = userMsg.files ?? [];
    setMessages((current) => {
      const next = [...(current[cardId] ?? [])];
      next.splice(agentIndex, 1, { role: "agent", text: "" });
      if (next[userIndex]?.role === "user") {
        next[userIndex] = { ...next[userIndex]!, failed: false, failedReason: undefined };
      }
      return { ...current, [cardId]: next };
    });
    await runChatTurn(cardId, text, files, text);
  };

  /**
   * Orphan / failed user turn → same as Stop: pull text+files back into the composer
   * (replacing any half-typed draft) and remove the bubble(s) from the thread.
   *
   * The draft and its attachments come from the persisted ``retry_draft``
   * when present, not from in-memory ``File`` objects (which a refresh destroys).
   * Effects with an uncertain outcome require an explicit reconcile confirmation
   * before the retry repeats an external action.
   */
  const retryFailedMessage = (cardId: string, userIndex: number) => {
    if (streamingCards[cardId] || cardId === "overview") return;
    const userMsg = (messages[cardId] ?? [])[userIndex];
    if (!userMsg || userMsg.role !== "user" || !userMsg.failed) return;
    const effects = userMsg.effects ?? [];
    if (effects.length > 0) {
      // Opening the dialog sends nothing and reads nothing; only "continue" does.
      setReconcile({ cardId, userIndex, effects });
      return;
    }
    void restoreFailedDraft(cardId, userIndex);
  };

  /** The part of a retry that runs only after the user agreed (or there was nothing to reconcile). */
  const restoreFailedDraft = async (cardId: string, userIndex: number) => {
    if (retryBusyRef.current) return;
    const userMsg = (messages[cardId] ?? [])[userIndex];
    if (!userMsg || userMsg.role !== "user" || !userMsg.failed) return;
    retryBusyRef.current = true;
    try {
      const draft = userMsg.retryDraft;
      const text = draft?.text ?? userMsg.text;
      let files: File[] = [];
      let unresolved: UnresolvedAttachment[] = [];
      if (draft) {
        // Re-fetch through the authorized endpoint. A file that changed, vanished or
        // cannot be read is reported, never dropped: it blocks submit until the user
        // reselects or removes it.
        ({ files, unresolved } = await restoreRetryAttachments(draft, cardId, readWorkspaceFile));
      } else {
        // No persisted draft: use the bubble's own files, but only ones that carry bytes. A
        // history stub (``recvs`` rehydrated as ``data: ''`` + path) is not a file: staging it
        // would put a zero-byte attachment in the composer that the user could then send.
        for (const f of userMsg.files ?? []) {
          if (f instanceof File) files.push(f);
          else if (f.data.trim()) files.push(chatFileToFile(f));
          else unresolved.push({ name: f.name, reason: "reselect" });
        }
      }
      // The task may have been deleted while the attachments were being read.
      if (!tasksRef.current.some((task) => task.id === cardId)) return;

      setMessages((current) => {
        const next = [...(current[cardId] ?? [])];
        if (next[userIndex]?.role !== "user" || !next[userIndex]?.failed) return current;
        const after = next[userIndex + 1];
        const removeCount = after?.role === "agent" ? 2 : 1;
        next.splice(userIndex, removeCount);
        return { ...current, [cardId]: next };
      });
      const fileNames = files.map((f) => f.name).join("、");
      const uploadOnly =
        files.length > 0 && (!text.trim() || text === `${t("app.uploadedPrefix")}${fileNames}`);
      setChatDrafts((current) => ({
        ...current,
        [cardId]: uploadOnly ? "" : text,
      }));
      setChatAttachments((current) => ({
        ...current,
        [cardId]: files,
      }));
      setUnresolvedAttachments((current) => {
        if (!unresolved.length && !current[cardId]) return current;
        return { ...current, [cardId]: unresolved };
      });
      if (taskAtCardIndex(tasksRef.current, currentIndexRef.current)?.id === cardId) {
        if (!chatExpanded) setChatExpanded(true);
        queueMicrotask(() => activeChatInputRef.current?.focus());
      }
    } finally {
      retryBusyRef.current = false;
    }
  };

  const handleChatSubmit = (event: FormEvent) => {
    event.preventDefault();
    const cardId = currentCard.id;
    if (Date.now() < (suppressSubmitUntilByCardRef.current[cardId] ?? 0)) return;
    const files = chatAttachments[cardId] ?? [];
    if (!currentChatDraft.trim() && !files.length) return;
    if (!chatExpanded) setChatExpanded(true);
    if (modelSwitchPendingRef.current.has(cardId)) {
      showToast(t("modelSwitch.pending"));
      return;
    }
    // Busy → queue (replace prior queue); idle → send now.
    if (streamingCards[cardId]) {
      enqueueFollowUp(cardId, currentChatDraft, files);
      return;
    }
    void sendMessage(currentChatDraft, cardId, files);
  };

  const addChatAttachments = (cardId: string, fileList: FileList | File[] | null) => {
    if (!fileList?.length) return;
    const next = Array.from(fileList);
    setChatAttachments((current) => ({
      ...current,
      [cardId]: [...(current[cardId] ?? []), ...next],
    }));
    // Choosing files again is how the user resolves a flagged attachment.
    setUnresolvedAttachments((current) => {
      if (!current[cardId]?.length) return current;
      const rest = { ...current };
      delete rest[cardId];
      return rest;
    });
  };

  const { isFileDragOver, dropProps: composerDropProps } = useComposerFileDrop({
    enabled: Boolean(currentCard?.id),
    onFiles: (files) => {
      addChatAttachments(currentCard.id, files);
      setChatExpanded(true);
    },
  });

  /** Paste any clipboard file (screenshot, copied file, …) ≡ paperclip attach. */
  const handleChatPaste = (cardId: string, event: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const files = filesFromClipboard(event.clipboardData);
    if (!files.length) return;
    addChatAttachments(cardId, files);
    const text = event.clipboardData.getData("text/plain");
    // File-only paste (e.g. screenshot): block browser stuffing binary into the input.
    if (!text) event.preventDefault();
  };

  const removeUnresolvedAttachment = (cardId: string, index: number) => {
    setUnresolvedAttachments((current) => ({
      ...current,
      [cardId]: (current[cardId] ?? []).filter((_, i) => i !== index),
    }));
  };

  const removeChatAttachment = (cardId: string, index: number) => {
    setChatAttachments((current) => ({
      ...current,
      [cardId]: (current[cardId] ?? []).filter((_, i) => i !== index),
    }));
  };

  const expandChatFromStrip = () => {
    if (!chatExpanded) setChatExpanded(true);
  };

  const suppressCardOpenRef = useRef(false);
  const dragXRef = useRef(0);

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType === "mouse" && event.button !== 0) return;
    if ((event.target as HTMLElement).closest("button, input, textarea, a, [data-card-interactive]")) return;
    dragOrigin.current = event.clientX;
    dragXRef.current = 0;
    suppressCardOpenRef.current = false;
    setIsDragging(true);
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (dragOrigin.current === null) return;
    const dx = Math.max(-120, Math.min(120, event.clientX - dragOrigin.current));
    if (Math.abs(dx) > 12) suppressCardOpenRef.current = true;
    dragXRef.current = dx;
    setDragX(dx);
  };

  const handlePointerUp = () => {
    // setPointerCapture on the swipe surface often suppresses child `click`,
    // so open focus on tap-up here (not only via TaskCard onClick).
    const dx = dragXRef.current;
    const wasTracking = dragOrigin.current !== null;
    const suppressOpen = suppressCardOpenRef.current;
    if (dx < -58) {
      mobileHaptic(8);
      goTo(currentIndex + 1);
    } else if (dx > 58) {
      mobileHaptic(8);
      goTo(currentIndex - 1);
    } else {
      setDragX(0);
      dragXRef.current = 0;
      if (wasTracking && !suppressOpen && !chatExpanded) {
        setChatExpanded(true);
      }
    }
    dragOrigin.current = null;
    suppressCardOpenRef.current = false;
    setIsDragging(false);
  };

  const openChatFromCard = () => {
    // Keyboard / leftover click path (pointer tap already handled in handlePointerUp).
    if (suppressCardOpenRef.current) {
      suppressCardOpenRef.current = false;
      return;
    }
    if (!chatExpanded) setChatExpanded(true);
  };

  const createTask = async (
    description: string,
    category: string,
    files: File[] = [],
    /** Fresh-start from a model-switch notice: keep the old task's workspace / agent pack and
     *  bind to exactly the backend the user was shown (no re-pick). */
    bind?: { workspace?: string; agent?: string; backend?: BackendRef | "default"; plan?: ModelSwitchPlan },
  ) => {
    const clean = description.trim();
    const pendingFiles = files;
    const userVisible =
      clean || (pendingFiles.length ? `${t("app.uploadedPrefix")}${pendingFiles.map((file) => file.name).join("、")}` : "");
    if (!userVisible) throw new Error("empty task");

    // Always re-resolve against the live pool; pickPreferredAi keeps real keys
    // ahead of unselected placeholders without deleting any connected model.
    // A clean start from the model-switch notice skips this: its backend was verified.
    let resolvedAiId: string | null;
    let boundBackend: BackendRef | undefined;
    if (bind?.backend === "default") {
      // The free-model default the user was shown, and only that: never "the preferred AI"
      // of a pool that changed since.
      const ai = bind.plan ? await ensureExactDefaultAi(bind.plan) : null;
      if (!ai?.id) {
        showToast(t("modelSwitch.stale"));
        throw new Error("previewed default unavailable");
      }
      resolvedAiId = ai.id;
    } else if (bind?.backend) {
      boundBackend = bind.backend;
      resolvedAiId = bind.backend.type === "ai" ? bind.backend.id : null;
    } else {
      const ais = await listAis();
      resolvedAiId = pickPreferredAi(ais, aiId)?.id ?? null;
      if (!resolvedAiId) {
        // Empty pool (free mode) → resolve remote defaults only when a task needs an AI.
        const ai = await ensureDefaultAi(aiId);
        if (!ai?.id) {
          showToast(t("app.toastNoAi"));
          setOpenModelsOnce(true);
          throw new Error("no ai");
        }
        resolvedAiId = ai.id;
      }
    }
    if (resolvedAiId) {
      setAiId(resolvedAiId);
      writeStoredAiId(resolvedAiId);
    }
    // First-turn title: same string as the optimistic UI. Stop on an empty chat
    // resets via applyTitleFromChat(..., { emptyMeansDefault: true }).
    const title = titleFromPrompt(clean || userVisible, language);
    let session;
    try {
      // Step 2: pass Gateway default agent into Session (capability pack root).
      const taskAgent = bind?.agent || defaultAgent;
      session = await createSession(resolvedAiId ?? "", bind?.workspace || workspace, {
        ...(taskAgent ? { agent: taskAgent } : {}),
        ...(boundBackend ? { backend: boundBackend } : {}),
      });
    } catch (e) {
      showToast(e instanceof Error ? e.message : t("app.toastCreateTaskFailed"));
      throw e;
    }
    await setTitle(session.id, title).catch(() => {});
    const summarySeed = clean || userVisible;
    const newTask = {
      ...sessionToTask(session, title, {
        summary: t("app.taskReceivedSummary", {
          text: summarySeed.slice(0, 58) + (summarySeed.length > 58 ? "…" : ""),
        }),
        status: "working",
        progress: 0,
      }, language),
      category: category || t("app.freeTask"),
    };
    setTasks((current) => [newTask, ...current]);
    const storedFiles = pendingFiles.length ? await filesToChatFiles(pendingFiles) : [];
    const stampedAt = new Date().toISOString();
    setMessages((current) => ({
      ...current,
      [newTask.id]: [
        {
          role: "user",
          text: userVisible,
          files: storedFiles.length ? storedFiles : undefined,
          createdAt: stampedAt,
        },
        { role: "agent", text: "" },
      ],
    }));
    setToast(t("app.toastTaskCreated"));
    window.setTimeout(() => setToast(null), 2600);

    // A clean start sends with the revision verified for the new session; any other new
    // task starts a first turn the Gateway approves by itself (no history yet).
    let firstGuard: RecipientsGuard | undefined;
    if (bind?.plan) {
      const revision = await sessionMatchesPreview(session.id, bind.plan);
      if (!revision) {
        // The new session would send somewhere other than what the user approved: remove it
        // and send nothing.
        await deleteSession(session.id).catch(() => {});
        setTasks((current) => current.filter((item) => item.id !== session.id));
        setMessages((current) => {
          const next = { ...current };
          delete next[session.id];
          return next;
        });
        showToast(t("modelSwitch.stale"));
        throw new Error("new session does not match the previewed receivers");
      }
      firstGuard = { expected: revision };
    }
    void runChatTurn(newTask.id, clean, pendingFiles, userVisible, firstGuard);

    return newTask;
  };

  /** Preset chip → expand focus chat, then same path as a typed send (stream in FocusChatThread). */
  const sendQuickAction = async (action: string, cardId: string) => {
    const clean = action.trim();
    if (!clean) return;
    if (streamingCards[cardId]) return;

    if (cardId === "overview") {
      // Overview has no Session — create a task and jump into its dialog.
      const nextIndex = cardIndexForTask(0);
      try {
        await createTask(clean, t("app.freeTask"));
        setMainView("workspace");
        setSidebarOpen(false);
        setSearchOpen(false);
        setCurrentIndex(nextIndex);
        setDragX(0);
        setChatExpanded(true);
      } catch {
        // createTask already toasted
      }
      return;
    }

    if (!chatExpanded) setChatExpanded(true);
    await sendMessage(clean, cardId);
  };

  const viewCreatedTask = (task: Task) => {
    // Prefer task id; fall back to front (create prepends newest).
    const index = tasks.findIndex((item) => item.id === task.id);
    const nextIndex = index >= 0
      ? cardIndexForTask(index)
      : cardIndexForTask(0);
    setMainView("workspace");
    setSidebarOpen(false);
    setSearchOpen(false);
    setGlobalSearch("");
    setCurrentIndex(nextIndex);
    setDragX(0);
    setCardTransition(null);
    setChatExpanded(true);
    taskStatusTipTaskIdRef.current = task.id;
    maybeShowTaskStatusTip();
  };

  const useTemplate = (template: TaskTemplate) => {
    if (!SHOW_OVERVIEW_AND_TEMPLATES) {
      openNewTask(template.starterPrompt, template.category, "workspace");
      return;
    }
    openNewTask(template.starterPrompt, template.category, "templates");
  };

  const createTemplate = (title: string, category: string, prompt: string) => {
    setCustomTemplates((current) => [
      ...current,
      {
        id: `template-${Date.now()}`,
        title,
        category,
        description: t("template.custom.description"),
        starterPrompt: prompt,
        deliverables: [t("template.custom.deliverables")],
        cadence: t("template.custom.cadence"),
        icon: SquareStack,
      },
    ]);
    setToast(t("app.toastTemplateSaved"));
    window.setTimeout(() => setToast(null), 2400);
  };

  useEffect(() => {
    document.documentElement.dataset.haptics = "on";
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setSidebarCollapsed(false);
        setSidebarOpen(true);
        setSearchOpen(true);
        window.setTimeout(() => globalSearchRef.current?.focus(), 50);
        return;
      }
      // Deliberate: no ⌘/Ctrl N for new task, which conflicts with Edge's new window; the sidebar button no longer shows it either.
      if (artifactTask) {
        if (event.key === "Escape") {
          closeArtifact();
        }
        return;
      }
      if (searchOpen && event.key === "Escape") {
        setSearchOpen(false);
        return;
      }
      if (chatExpanded && event.key === "Escape") {
        collapseChat();
        return;
      }
      const target = event.target as HTMLElement;
      const inField = ["INPUT", "TEXTAREA"].includes(target.tagName);
      // Task flip: ←/→ when not typing; Alt+←/→ also works inside the composer.
      if (
        mainView === "workspace"
        && (event.key === "ArrowLeft" || event.key === "ArrowRight")
        && (!inField || event.altKey)
      ) {
        event.preventDefault();
        if (event.key === "ArrowLeft") goTo(currentIndex - 1, true, { keepExpanded: chatExpanded });
        else goTo(currentIndex + 1, true, { keepExpanded: chatExpanded });
        return;
      }
      if (inField) return;
      if (mainView !== "workspace") {
        if (event.key === "Escape") {
          if (mainView === "new-task") returnToPreviousView();
          else goHome();
        }
        return;
      }
      if (event.key === "Escape") setSidebarOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [artifactTask, chatExpanded, collapseChat, currentIndex, goHome, goTo, mainView, returnToPreviousView, searchOpen]);

  useEffect(() => () => {
    if (transitionTimer.current) window.clearTimeout(transitionTimer.current);
    if (softEnterTimer.current) window.clearTimeout(softEnterTimer.current);
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    expandFocusGenRef.current += 1;
  }, []);

  const visibleSidebarTasks = sortTasksByPin(
    sidebarPanel === "pending" ? pendingTasks
    : sidebarPanel === "deliveries" ? deliveryTasks
    : sidebarPanel === "working" ? workingTasks
    : tasks,
    pinnedTaskIds,
  );
  const renderCardAt = (index: number, openChat?: () => void) => {
    const task = taskAtCardIndex(tasks, index);
    return task
      ? <TaskCard task={task} onOpenArtifact={openArtifact} onDelete={deleteTask} onOpenChat={openChat} />
      : <OverviewCard tasks={tasks} onOpenChat={openChat} onOpenSignal={(kind) => openSignal(kind, { toggle: true })} />;
  };

  const renderTaskUnit = (index: number, interactive: boolean, visualExpanded = false) => {
    const unitCard = cards[index] ?? cards[0];
    if (!unitCard) return null;
    const unitTask = taskAtCardIndex(tasks, index);
    const focusTask = focusChecklistTask(unitTask);
    const unitMessages = messages[unitCard.id] ?? [];
    const unitDraft = chatDrafts[unitCard.id] ?? "";
    const expanded = interactive ? chatExpanded : visualExpanded;
    const unitBusy = !!streamingCards[unitCard.id];
    const unitQueued = queuedSends[unitCard.id] ?? null;
    const unitCanSend =
      !!unitDraft.trim() || (chatAttachments[unitCard.id] ?? []).length > 0;
    const unitHasDelivery = !!unitTask && unitTask.newDeliverables.length > 0;
    const openUnitChest = () => {
      if (!unitHasDelivery || !unitTask) {
        showToast(t("app.toastNoDeliveries"));
        return;
      }
      openArtifact(unitTask, undefined, "new");
    };

    return (
      <div className={`card-chat-unit ${expanded ? "chat-expanded" : ""} ${expanded && contextPanelCollapsed ? "context-collapsed" : ""}`}>
        <div className="mobile-card-peek" aria-hidden="true" />
        <div className="card-chat-pair">
        <div className="task-context-stack">
          {expanded && interactive && (
            <div className="context-panel-toolbar">
              <button
                type="button"
                className="context-panel-toggle"
                onClick={() => setContextPanelCollapsed(true)}
                aria-label={t("app.collapseContext")}
                aria-expanded={!contextPanelCollapsed}
              >
                <PanelLeftClose size={15} />
              </button>
              <span className="context-panel-toolbar-label">{t("app.contextPanel")}</span>
            </div>
          )}
          <div className="card-transition-frame">
            <div
              className={`card-swipe-surface ${interactive && isDragging ? "dragging" : ""}`}
              onPointerDown={interactive ? handlePointerDown : undefined}
              onPointerMove={interactive ? handlePointerMove : undefined}
              onPointerUp={interactive ? handlePointerUp : undefined}
              onPointerCancel={interactive ? handlePointerUp : undefined}
              aria-hidden={expanded || undefined}
              inert={expanded ? true : undefined}
            >
              {renderCardAt(index, interactive ? openChatFromCard : undefined)}
            </div>
            <div className="compact-card-layer" aria-hidden={!expanded} inert={!expanded ? true : undefined}>
              {expanded ? (
                <div className="compact-card-shell focus-info-shell">
                  <TaskFocusDetails
                    task={focusTask}
                    tasks={tasks}
                    todoSegments={unitTask ? (todoSegmentsByTask[unitTask.id] ?? []) : []}
                    selectedSegmentId={unitTask ? (todoSegmentSelection[unitTask.id] ?? "live") : "live"}
                    onSelectTodoSegment={unitTask ? ((segId) => { void selectTodoSegment(unitTask.id, segId); }) : undefined}
                    onOpenArtifact={openArtifact}
                  />
                </div>
              ) : unitTask ? (
                <CompactTaskContext task={unitTask} onOpenArtifact={openArtifact} onDelete={interactive ? deleteTask : undefined} />
              ) : (
                <CompactOverviewContext
                  tasks={tasks}
                  onOpenSignal={(kind) => openSignal(kind, { toggle: true })}
                />
              )}
            </div>
          </div>

          {!expanded && (
            <div className="card-pagination" aria-label={t("app.cardPagination")}>
              <span className="swipe-hint"><ArrowLeft size={12} /> {t("app.swipeHint")} <ArrowRight size={12} /></span>
              <div>
                {cards.map((card, cardIndex) => (
                  <button
                    key={card.id}
                    type="button"
                    className={index === cardIndex ? "active" : ""}
                    onClick={() => interactive && goTo(cardIndex)}
                    disabled={!interactive}
                    aria-label={t("app.switchTo", { title: card.title })}
                  />
                ))}
              </div>
              <span>{String(index + 1).padStart(2, "0")} / {String(cards.length).padStart(2, "0")}</span>
            </div>
          )}
        </div>

        <section
          className={`context-chat${interactive && isFileDragOver ? " is-file-drag-over" : ""}`}
          aria-label={t("app.aboutChatTitle", { title: unitCard.title })}
          {...(interactive ? composerDropProps : {})}
          onClick={(event) => {
            if (!interactive || expanded) return;
            if ((event.target as HTMLElement).closest("[data-attach-control], button, a")) return;
            setChatExpanded(true);
          }}
        >
          {expanded && interactive && (
            <>
              <button
                type="button"
                className="card-arrow previous chat-pane-arrow"
                onClick={(event) => {
                  event.stopPropagation();
                  goTo(index - 1, true, { keepExpanded: true });
                }}
                disabled={index === 0}
                aria-label={t("app.ariaPrevCard")}
              >
                <ArrowLeft size={20} />
              </button>
              <button
                type="button"
                className="card-arrow next chat-pane-arrow"
                onClick={(event) => {
                  event.stopPropagation();
                  goTo(index + 1, true, { keepExpanded: true });
                }}
                disabled={index === cards.length - 1}
                aria-label={t("app.ariaNextCard")}
              >
                <ArrowRight size={20} />
              </button>
            </>
          )}
          <div className="chat-context-row">
            <div>
              {expanded && interactive && contextPanelCollapsed && (
                <button
                  type="button"
                  className="context-panel-toggle context-panel-toggle-in-chat"
                  onClick={() => setContextPanelCollapsed(false)}
                  aria-label={t("app.expandContext")}
                  aria-expanded={false}
                >
                  <PanelLeftOpen size={15} />
                </button>
              )}
              <AgentMark /><span>{expanded ? t("app.studioHeader") : t("app.about")} <strong>{unitCard.title}</strong>{!expanded && t("app.ofChat")}</span>
            </div>
            {expanded && interactive && cards.length > 0 && (
              <div className="focus-card-pager" role="navigation" aria-label={t("app.cardPagination")}>
                <button
                  type="button"
                  className="focus-card-pager-btn"
                  onClick={() => goTo(index - 1, true, { keepExpanded: true })}
                  disabled={index === 0}
                  aria-label={t("app.ariaPrevCard")}
                >
                  <ArrowLeft size={14} />
                </button>
                <span className="focus-card-pager-label" aria-live="polite">
                  {String(index + 1).padStart(2, "0")} / {String(cards.length).padStart(2, "0")}
                </span>
                <button
                  type="button"
                  className="focus-card-pager-btn"
                  onClick={() => goTo(index + 1, true, { keepExpanded: true })}
                  disabled={index === cards.length - 1}
                  aria-label={t("app.ariaNextCard")}
                >
                  <ArrowRight size={14} />
                </button>
              </div>
            )}
            <div className="quick-actions">
              {expanded && (
                <>
                  <span className="agent-status-tooltip-wrap">
                    <button
                      type="button"
                      className={`chat-top-icon agent-status-icon ${unitBusy ? "busy" : ""}`}
                      aria-label={unitBusy ? t("app.agentThinking") : t("app.agentIdle")}
                    >
                      <svg
                        width="15"
                        height="15"
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        className="agent-status-clock"
                        aria-hidden="true"
                      >
                        <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
                        <path d="M3 3v5h5" />
                        <path className="agent-status-clock-hand" d="M12 7v5l4 2" />
                      </svg>
                    </button>
                    <span className="agent-status-tooltip" role="tooltip">
                      {unitBusy ? t("app.agentThinking") : t("app.agentIdle")}
                    </span>
                  </span>
                  <span className="agent-status-tooltip-wrap">
                    <button
                      type="button"
                      className={`chat-top-icon agent-status-icon ${unitBusy ? "busy" : ""}`}
                      aria-label={unitBusy ? t("app.agentThinking") : t("app.agentDone")}
                    >
                      <span className={`signal-orb ${unitBusy ? "red" : "green"}`} />
                    </button>
                    <span className="agent-status-tooltip" role="tooltip">
                      {unitBusy ? t("app.agentThinking") : t("app.agentDone")}
                    </span>
                  </span>
                  <span className="agent-status-tooltip-wrap">
                    <button
                      type="button"
                      className={`chat-top-icon agent-status-icon ${unitHasDelivery ? "has-delivery" : ""}`}
                      onClick={openUnitChest}
                      aria-label={unitHasDelivery ? t("app.viewDeliveries") : t("app.noDeliveriesShort")}
                    >
                      <TreasureVisual state={unitHasDelivery ? "ready" : "none"} size="mini" />
                    </button>
                    <span className="agent-status-tooltip" role="tooltip">
                      {unitHasDelivery ? t("app.viewDeliveries") : t("app.noDeliveriesShort")}
                    </span>
                  </span>
                  <button type="button" className="chat-new-task" onClick={() => openNewTask()} aria-label={t("app.newTask")}>
                    <Plus size={13} aria-hidden />
                    <span>{t("app.newTask")}</span>
                  </button>
                </>
              )}
              {!expanded && quickActions.map((action) => (
                <button
                  type="button"
                  key={action}
                  disabled={!interactive || unitBusy}
                  onClick={(event) => {
                    event.stopPropagation();
                    if (!interactive || unitBusy) return;
                    void sendQuickAction(action, unitCard.id);
                  }}
                >
                  {action}
                </button>
              ))}
            </div>
          </div>

          {expanded && (
            <>
              <FocusChatThread
                messages={unitMessages}
                typing={unitBusy}
                title={unitCard.title}
                progressLog={unitBusy ? (turnProgressLogs[unitCard.id] ?? null) : null}
                liveThinking={unitBusy ? (liveThinkingByCard[unitCard.id] ?? "") : ""}
                workspaceRoot={workspace}
                sessionId={unitCard.id}
                loadingHistory={historyLoadingIds.has(unitCard.id)}
                onFeedback={(index, kind) => setMessageFeedback(unitCard.id, index, kind)}
                onRegenerate={(index) => void regenerateAgentMessage(unitCard.id, index)}
                onRetry={(index) => void retryFailedMessage(unitCard.id, index)}
              />
              {unitTask?.hasTodoTrack && (
                <ExecutionStepsPanel steps={unitTask.steps} />
              )}
            </>
          )}

          {!expanded && <div className="latest-message">
            {unitMessages.slice(-1).map((message, messageIndex) => (
              <span key={`${message.role}-${messageIndex}`} className={message.role}>{message.text}</span>
            ))}
            {unitBusy && <span className="typing"><i /><i /><i /></span>}
          </div>}

          {(chatAttachments[unitCard.id] ?? []).length > 0 && (
            <div className="chat-pending-files" data-attach-control>
              {(chatAttachments[unitCard.id] ?? []).map((file, index) => (
                <span className="chat-pending-chip" key={`${file.name}-${file.size}-${index}`}>
                  <Paperclip size={13} />
                  <em>{file.name}</em>
                  <button
                    type="button"
                    data-attach-control
                    disabled={!interactive}
                    onClick={(event) => {
                      event.stopPropagation();
                      if (interactive) removeChatAttachment(unitCard.id, index);
                    }}
                    aria-label={t("app.removeFile", { name: file.name })}
                  >
                    <X size={12} />
                  </button>
                </span>
              ))}
            </div>
          )}

          {(unresolvedAttachments[unitCard.id] ?? []).length > 0 && (
            <div className="chat-unresolved-files" data-attach-control role="alert">
              {(unresolvedAttachments[unitCard.id] ?? []).map((item, index) => {
                const name = item.name || t("chat.attachmentUnresolved.unnamed");
                return (
                  <span className="chat-unresolved-chip" key={`${item.name}-${item.reason}-${index}`}>
                    <AlertTriangle size={13} />
                    <em>{t(`chat.attachmentUnresolved.${item.reason}`, { name })}</em>
                    <button
                      type="button"
                      data-attach-control
                      disabled={!interactive}
                      onClick={(event) => {
                        event.stopPropagation();
                        if (interactive) removeUnresolvedAttachment(unitCard.id, index);
                      }}
                      aria-label={t("app.removeFile", { name })}
                    >
                      {t("chat.attachmentUnresolved.remove")}
                    </button>
                  </span>
                );
              })}
            </div>
          )}

          {unitQueued && (
            <div className="chat-queued-send" data-attach-control>
              <span className="chat-queued-chip" title={unitQueued.display}>
                <em>
                  <span className="chat-queued-label">{t("app.queuedSend")}</span>
                  {unitQueued.display}
                </em>
                <button
                  type="button"
                  data-attach-control
                  disabled={!interactive}
                  onClick={(event) => {
                    event.stopPropagation();
                    if (interactive) cancelQueuedSend(unitCard.id);
                  }}
                  aria-label={t("app.cancelQueuedSend")}
                  title={t("app.cancelQueuedSend")}
                >
                  <X size={12} />
                </button>
              </span>
            </div>
          )}

          <form
            onSubmit={interactive ? handleChatSubmit : (event) => event.preventDefault()}
            onClick={(event) => {
              if (!interactive || expanded) return;
              if ((event.target as HTMLElement).closest("[data-attach-control]")) return;
              expandChatFromStrip();
            }}
          >
            <button
              type="button"
              className="chat-attach-button"
              data-attach-control
              disabled={!interactive}
              onClick={(event) => {
                event.stopPropagation();
                if (interactive) attachInputRef.current?.click();
              }}
              aria-label={t("app.attach")}
            >
              <Paperclip size={20} />
            </button>
            <input
              ref={interactive ? attachInputRef : undefined}
              data-attach-control
              type="file"
              multiple
              hidden
              onChange={(event) => {
                if (!interactive) return;
                addChatAttachments(unitCard.id, event.target.files);
                event.target.value = "";
              }}
            />
            <textarea
              ref={interactive ? activeChatInputRef : undefined}
              rows={1}
              value={unitDraft}
              onChange={(event) => interactive && setChatDrafts((current) => ({ ...current, [unitCard.id]: event.target.value }))}
              onFocus={() => interactive && setChatExpanded(true)}
              onPaste={(event) => {
                if (!interactive) return;
                handleChatPaste(unitCard.id, event);
              }}
              onKeyDown={(event) => {
                if (!interactive) return;
                onComposerEnterKey(event, unitDraft, (next, cursor) => {
                  setChatDrafts((current) => ({ ...current, [unitCard.id]: next }));
                  queueMicrotask(() => {
                    const el = activeChatInputRef.current;
                    if (!el) return;
                    el.selectionStart = el.selectionEnd = cursor;
                  });
                });
              }}
              placeholder={t("app.composerPlaceholder", { title: unitCard.title })}
              aria-label={t("app.ariaChatContent")}
              readOnly={!interactive}
            />
            {unitBusy ? (
              <div className="chat-send-actions" data-attach-control>
                <button
                  type="submit"
                  className="send-button"
                  disabled={!interactive || !unitCanSend}
                  aria-label={t("app.queueSend")}
                  title={t("app.queueSend")}
                >
                  <Send size={16} />
                </button>
                <button
                  type="button"
                  className="send-button stop-button"
                  disabled={!interactive}
                  onPointerDown={(event) => {
                    // preventDefault: avoid mouseup activating the Send that replaces this button.
                    event.preventDefault();
                    event.stopPropagation();
                    if (interactive) stopChat(unitCard.id);
                  }}
                  aria-label={t("app.stop")}
                  title={t("app.stop")}
                >
                  <Square size={14} fill="currentColor" />
                </button>
              </div>
            ) : (
              <button
                type="submit"
                className="send-button"
                disabled={!interactive || !unitCanSend}
                aria-label={t("app.send")}
                title={t("app.send")}
              >
                <Send size={16} />
              </button>
            )}
          </form>
        </section>
        </div>
      </div>
    );
  };

  const liveArtifactTask = artifactTask
    ? (tasks.find((t) => t.id === artifactTask.id) ?? artifactTask)
    : null;

  return (
    <div className={`app-shell ${sidebarCollapsed ? "sidebar-collapsed" : ""}`} data-main-view={mainView}>
      {!bootReady && (
        <div className="workspace-gate" aria-busy="true">
          <div className="workspace-gate-card">
            <BrandLogo size="hero" />
            <p>{t("app.connecting")}</p>
          </div>
        </div>
      )}
      {gatewayHealth.status === "offline" && (
        <div className="gateway-conn-banner offline" role="status" aria-live="polite">
          <WifiOff size={15} />
          <span>{t("app.gatewayOffline")}</span>
          <button type="button" onClick={() => gatewayHealth.probeNow()}>
            {t("app.retry")}
          </button>
        </div>
      )}
      {gatewayHealth.status === "degraded" && (
        <div className="gateway-conn-banner degraded" role="alert">
          <AlertTriangle size={15} />
          <span>{t("app.gatewaySpaMissing")}</span>
        </div>
      )}
      <button
        type="button"
        className={`mobile-sidebar-scrim ${sidebarOpen ? "visible" : ""}`}
        onClick={() => setSidebarOpen(false)}
        aria-label={t("app.closeSidebar")}
      />

      <aside id="main-sidebar" className={`sidebar ${sidebarOpen ? "open" : ""}`}>
        <div className="sidebar-topline">
          <div className="signal-controls" aria-label={t("app.ariaTaskReminders")}>
            <button type="button" className={sidebarPanel === "pending" ? "active" : ""} onClick={() => openSignal("pending", { toggle: true })}>
              <span className="signal-orb red"><span>{pendingCount}</span></span>
              <span>{t("app.pending")}</span>
            </button>
            <button type="button" className={sidebarPanel === "deliveries" ? "active" : ""} onClick={() => openSignal("deliveries", { toggle: true })}>
              <span className="signal-treasure"><TreasureVisual state="ready" size="mini" /><span>{deliveryTasks.length}</span></span>
              <span>{t("app.deliveries")}</span>
            </button>
          </div>
          <div className="sidebar-topline-actions">
            <button
              type="button"
              className="sidebar-collapse-btn desktop-only"
              onClick={() => setSidebarCollapsed(true)}
              aria-label={t("app.collapseSidebar")}
              aria-controls="main-sidebar"
            >
              <PanelLeftClose size={16} />
            </button>
            <button type="button" className="mobile-close" onClick={() => setSidebarOpen(false)} aria-label={t("app.ariaCloseSidebar")}><X size={18} /></button>
          </div>
        </div>

        <button type="button" className="brand-block" onClick={() => openNewTask()} aria-label={t("app.newTask")}>
          <BrandLogo />
          <div><strong>HaiTun</strong><span>Agent</span></div>
        </button>

        <button type="button" className="new-task-button" onClick={() => openNewTask()}>
          <Plus size={18} /> {t("app.newTask")}
        </button>

        <div className={`global-search ${searchOpen ? "open" : ""}`}>
          <label>
            <Search size={15} />
            <input
              ref={globalSearchRef}
              value={globalSearch}
              onFocus={() => setSearchOpen(true)}
              onChange={(event) => { setGlobalSearch(event.target.value); setSearchOpen(true); }}
              placeholder={SHOW_OVERVIEW_AND_TEMPLATES ? t("app.searchTasksOrTemplates") : t("app.searchTasks")}
              aria-label={SHOW_OVERVIEW_AND_TEMPLATES ? t("app.searchAriaAll") : t("app.searchAriaTasks")}
            />
            <kbd>⌘ K</kbd>
          </label>
          {searchOpen && normalizedSearch && (
            <div className="global-search-results">
              {taskSearchResults.length > 0 && <span className="search-group-title">{t("app.historyGroup")}</span>}
              {taskSearchResults.map((task) => (
                <button
                  type="button"
                  key={task.id}
                  onPointerEnter={() => void ensureHistory(task.id)}
                  onClick={() => selectTask(task)}
                >
                  <History size={14} /><span><strong>{task.shortTitle}</strong><em>{task.category} · {displayTaskStatusLabel(task.status, task.statusLabel, language)}</em></span><ChevronRight size={13} />
                </button>
              ))}
              {SHOW_OVERVIEW_AND_TEMPLATES && templateSearchResults.length > 0 && <span className="search-group-title">{t("app.templateGroup")}</span>}
              {SHOW_OVERVIEW_AND_TEMPLATES && templateSearchResults.map((template) => (
                <button type="button" key={template.id} onClick={() => {
                  setTemplateSearchSeed(template.title);
                  setMainView("templates");
                  setSidebarPanel(null);
                  setSidebarOpen(false);
                  setSearchOpen(false);
                }}>
                  <SquareStack size={14} /><span><strong>{template.title}</strong><em>{template.category} · {t("app.templateEntry")}</em></span><ChevronRight size={13} />
                </button>
              ))}
              {!taskSearchResults.length && !(SHOW_OVERVIEW_AND_TEMPLATES && templateSearchResults.length) && (
                <div className="search-empty">{SHOW_OVERVIEW_AND_TEMPLATES ? t("app.noSearchResultsAll") : t("app.noSearchResults")}</div>
              )}
            </div>
          )}
        </div>

        <nav className="primary-nav" aria-label={t("app.mainNav")}>
          {SHOW_OVERVIEW_AND_TEMPLATES && (
            <button type="button" className={mainView === "workspace" && currentIndex === 0 && !sidebarPanel ? "active" : ""} onClick={goHome}>
              <Grid2X2 size={18} /> {t("app.overview")} <ChevronRight size={15} />
            </button>
          )}
          <button type="button" className={mainView === "workspace" && (sidebarPanel === "history" || sidebarPanel === "pending" || sidebarPanel === "deliveries" || sidebarPanel === "working" || (!SHOW_OVERVIEW_AND_TEMPLATES && !sidebarPanel)) ? "active" : ""} onClick={() => setSidebarPanel((current) => current === "history" ? null : "history")}>
            <History size={18} /> {t("app.historyTasks")} {(sidebarPanel === "history" || sidebarPanel === "pending" || sidebarPanel === "deliveries" || sidebarPanel === "working") ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
          </button>

          <div className={`sidebar-task-panel ${sidebarPanel ? "visible" : ""}`}>
            <div className="panel-heading">
              <span>
                {sidebarPanel === "working"
                  ? t("app.working")
                  : sidebarPanel === "pending"
                    ? t("app.pending")
                    : sidebarPanel === "deliveries"
                      ? t("app.deliveries")
                      : t("app.recentTasks")}
              </span>
              <em>{sidebarPanel === "pending" ? pendingCount : visibleSidebarTasks.length}</em>
            </div>
            <div className="task-list">
              {visibleSidebarTasks.length === 0 && (
                <div className="task-list-empty">
                  {sidebarPanel === "pending"
                    ? t("app.noPending")
                    : sidebarPanel === "deliveries"
                      ? t("app.noDeliveries")
                      : sidebarPanel === "working"
                        ? t("app.noWorking")
                        : t("app.noTasks")}
                </div>
              )}
              {sidebarPanel === "pending" && (
                <PendingList
                  tasks={sortTasksByPin(tasks, pinnedTaskIds)}
                  busyTaskIds={Object.keys(streamingCards).filter((id) => streamingCards[id])}
                  onOpenTask={selectTask}
                  onAnswer={(task, message) => void sendMessageRef.current(message, task.id)}
                />
              )}
              {sidebarPanel !== "pending" && visibleSidebarTasks.map((task) => (
                <TaskRow
                  key={task.id}
                  task={task}
                  active={currentTask?.id === task.id}
                  pinned={pinnedIdSet.has(task.id)}
                  onSelect={() => selectTask(task)}
                  onPrefetch={() => void ensureHistory(task.id)}
                  onOpenArtifact={openArtifact}
                  onDelete={deleteTask}
                  onMigrate={beginMigrateTask}
                  onTogglePin={toggleTaskPin}
                />
              ))}
            </div>
          </div>

          {SHOW_OVERVIEW_AND_TEMPLATES && (
            <button type="button" className={mainView === "templates" ? "active" : ""} onClick={openTemplates}>
              <SquareStack size={18} /> {t("app.taskTemplates")} <ChevronRight size={15} />
            </button>
          )}
        </nav>

        <div className="sidebar-spacer" />
        <div className="sidebar-account">
          <UserHub
            selectedAiId={aiId}
            onSelectAi={(id) => {
              setAiId(id);
              writeStoredAiId(id);
            }}
            workspace={workspace}
            onChangeWorkspace={onChangeWorkspace}
            agent={defaultAgent}
            onChangeAgent={onChangeAgent}
            appdata={appdataPath}
            onToast={showToast}
            // While the gate is unsettled or the login window is open, do not auto-open the model pool; dialogs would stack
            openModelsOnMount={bootReady && authGate === "passed" && openModelsOnce}
            onModelsAutoOpened={() => setOpenModelsOnce(false)}
            openPanelRequest={hubOpenRequest}
            loginRequired={authGate === "open"}
            /* Let the user through first, then recheck.
               First: under the hard gate onClose only fires after a successful login, and recheckAuthGate is a
               network round trip; waiting for it would keep loginRequired true and briefly flash the account panel
               over the login window. Then recheck: if the user is really still logged out (an edge path
               closed the window), recheckAuthGate closes the gate again instead of admitting them to a workbench
               with no usable default model. */
            onLoginGateDone={() => {
              setAuthGate("passed");
              void recheckAuthGate();
            }}
            /* Re-evaluate the gate after logout. The gate is probed only at startup, but logout happens inside
               the login panel; without a recheck authGate stays `passed`, the login window gets a ✕ and closes
               on a backdrop click, and the gate exists only at cold start. */
            onLoginStateChanged={() => {
              void recheckAuthGate();
            }}
            onAisChanged={(ais: AiInfo[]) => {
              if (ais.length === 0) {
                setAiId(null);
                writeStoredAiId(null);
                return;
              }
              const preferred = pickPreferredAi(ais, aiId);
              setAiId(preferred?.id ?? null);
              if (preferred?.id) writeStoredAiId(preferred.id);
            }}
          />
        </div>
      </aside>

      {sidebarCollapsed && (
        <button
          type="button"
          className="sidebar-expand-rail"
          onClick={() => setSidebarCollapsed(false)}
          aria-label={t("app.expandSidebar")}
          aria-controls="main-sidebar"
          aria-expanded={false}
        >
          <PanelLeftOpen size={16} />
        </button>
      )}

      <main className={`main-stage ${chatExpanded ? "chat-focus-mode" : ""}`}>
        <header className={`stage-topbar ${chatExpanded ? "stage-topbar-focus" : ""}`}>
          <div className="stage-leading-actions">
            <button type="button" className="mobile-menu-button" onClick={() => setSidebarOpen(true)} aria-label={t("app.openSidebar")} aria-controls="main-sidebar" aria-expanded={sidebarOpen}><Menu size={21} /></button>
            {mainView !== "workspace" && (
              <button
                type="button"
                className="view-back-button"
                onClick={() => returnToPreviousView()}
                aria-label={t("app.back")}
              >
                <ArrowLeft size={17} />
                <span>
                  {mainView === "new-task" && newTaskReturnView === "templates" && SHOW_OVERVIEW_AND_TEMPLATES
                    ? t("app.backTemplates")
                    : SHOW_OVERVIEW_AND_TEMPLATES
                      ? t("app.backOverview")
                      : t("app.backTasks")}
                </span>
              </button>
            )}
          </div>
          {!chatExpanded && (
            <div className="stage-actions">
              <button type="button" className="topbar-create-button" onClick={() => openNewTask()} aria-label={t("app.newTask")}>
                <Plus size={15} aria-hidden />
                <span>{t("app.newTask")}</span>
              </button>
            </div>
          )}
        </header>

        {mainView === "workspace" && cards.length === 0 && (
          <section className="workspace-empty" aria-label={t("app.noTasks")}>
            <AgentMark />
            <h1>{t("app.emptyTitle")}</h1>
            <p>{t("app.emptyDesc")}</p>
            <button type="button" className="topbar-create-button" onClick={() => openNewTask()} aria-label={t("app.newTask")}>
              <Plus size={15} aria-hidden />
              <span>{t("app.newTask")}</span>
            </button>
          </section>
        )}

        {mainView === "workspace" && cards.length > 0 && (
          <section className={`card-stage ${chatExpanded ? "chat-focus-stage" : ""}`} aria-label={t("app.taskCards")}>
            {!chatExpanded && (
              <button type="button" className="card-arrow previous" onClick={() => goTo(currentIndex - 1)} disabled={currentIndex === 0} aria-label={t("app.ariaPrevCard")}><ArrowLeft size={20} /></button>
            )}

            <div className="task-unit-frame">
              {cardTransition && (
                <div key={`exit-${cardTransition.token}`} className={`card-chat-unit-layer card-motion-exit ${cardTransition.direction}`} aria-hidden="true" inert>
                  {renderTaskUnit(cardTransition.from, false, cardTransition.fromExpanded)}
                </div>
              )}
              <div
                key={`current-${currentCard.id}`}
                className={`card-chat-unit-layer ${isDragging ? "dragging" : ""} ${cardTransition ? `card-motion-enter ${cardTransition.direction}` : ""} ${focusSoftEnter ? "focus-soft-enter" : ""}`}
                style={{ transform: `translateX(${dragX}px) rotate(${dragX * 0.012}deg)` }}
              >
                {renderTaskUnit(currentIndex, true)}
              </div>
            </div>

            {!chatExpanded && (
              <button type="button" className="card-arrow next" onClick={() => goTo(currentIndex + 1)} disabled={currentIndex === cards.length - 1} aria-label={t("app.ariaNextCard")}><ArrowRight size={20} /></button>
            )}
          </section>
        )}

        {mainView === "new-task" && (
          <NewTaskWorkspace
            key={newTaskSession}
            draft={newTaskDraft}
            category={newTaskCategory || t("app.freeTask")}
            setDraft={setNewTaskDraft}
            setCategory={setNewTaskCategory}
            onBack={goHome}
            onOpenTemplates={openTemplates}
            onCreate={createTask}
            onViewTask={viewCreatedTask}
            showTemplatesEntry={SHOW_OVERVIEW_AND_TEMPLATES}
            backLabel={SHOW_OVERVIEW_AND_TEMPLATES ? undefined : t("app.backTasks")}
          />
        )}

        {SHOW_OVERVIEW_AND_TEMPLATES && mainView === "templates" && (
          <TemplateLibrary key={templateSearchSeed || "all-templates"} templates={templates} initialSearch={templateSearchSeed} onBack={goHome} onUseTemplate={useTemplate} onCreateTemplate={createTemplate} />
        )}
      </main>

      {liveArtifactTask && (
        <ArtifactDrawer
          task={liveArtifactTask}
          listMode={artifactListMode}
          initialFile={artifactInitialFile}
          workspaceRoot={workspace}
          files={collectDeliverableFiles(
            liveArtifactTask.deliverables,
            messages[liveArtifactTask.id] ?? [],
          )}
          onClose={closeArtifact}
        />
      )}
      {firstRunOpen && (
        <FirstRunGuide
          onClose={closeFirstRun}
          onConfigureModels={configureFirstRun}
          onStartTask={startTaskFirstRun}
        />
      )}
      {firstRunSpotlightStep === 1 && (
        <FirstRunSpotlight step={1} onConfirm={() => confirmFirstRunSpotlight(1)} onSkip={skipFirstRunGuide} />
      )}
      {firstRunSpotlightStep === 2 && (
        <FirstRunSpotlight step={2} onConfirm={() => confirmFirstRunSpotlight(2)} onSkip={skipFirstRunGuide} />
      )}
      {firstRunSpotlightStep === 3 && (
        <FirstRunSpotlight step={3} onConfirm={() => confirmFirstRunSpotlight(3)} onSkip={skipFirstRunGuide} />
      )}
      {firstRunSpotlightStep === 4 && (
        <FirstRunSpotlight step={4} onConfirm={() => confirmFirstRunSpotlight(4)} onSkip={skipFirstRunGuide} />
      )}
      {taskStatusTipVisible &&
        mainView === "workspace" &&
        chatExpanded &&
        (taskStatusTipTaskIdRef.current == null ||
          currentTask?.id === taskStatusTipTaskIdRef.current) && (
          <TaskStatusTip onClose={closeTaskStatusTip} />
        )}
      {toast && <div className="toast" role="status" aria-live="polite"><Check size={16} /> {toast}</div>}
      {relocatePick ? (
        <PathPickerDialog
          open
          initialPath={
            relocatePick.step === "workspace"
              ? (relocatePick.workspace || workspace)
              : (defaultAgent || relocatePick.workspace || workspace)
          }
          title={
            relocatePick.step === "workspace"
              ? t("task.migratePickWorkspace")
              : t("task.migratePickAgent")
          }
          confirmLabel={t("task.migrateConfirm")}
          onCancel={() => setRelocatePick(null)}
          onConfirm={(path) => {
            if (relocatePick.step === "workspace") {
              setRelocatePick({
                task: relocatePick.task,
                step: "agent",
                workspace: path,
              });
              return;
            }
            void finishRelocate(
              relocatePick.task,
              relocatePick.workspace || workspace,
              path,
            );
          }}
        />
      ) : null}
      <AuthExpiredDialog
        show={authExpiredOpen}
        onRelogin={() => {
          void handleAuthExpiredRelogin();
        }}
      />
      <ToolApprovalDialog
        key={approvals[0]?.request.id}
        request={approvals[0]?.request ?? null}
        onAnswer={async (approve) => {
          const head = approvals[0];
          if (!head) return;
          const answered = await answerToolApproval(head.cardId, head.request.id, approve);
          if (!answered) showToast(t("approval.expired"));
          setApprovals((current) => current.filter((item) => item.request.id !== head.request.id));
        }}
      />
      <RetryReconcileDialog
        show={reconcile !== null}
        effects={reconcile?.effects ?? []}
        onCancel={() => setReconcile(null)}
        onContinue={() => {
          const pending = reconcile;
          setReconcile(null);
          if (pending) void restoreFailedDraft(pending.cardId, pending.userIndex);
        }}
      />
      <QuotaExceededDialog
        show={quotaExceededOpen}
        onClose={() => setQuotaExceededOpen(false)}
      />
      <ModelSwitchDialog
        show={modelSwitchActive !== null}
        reason={modelSwitchActive?.plan.reason ?? "rebind"}
        stale={modelSwitchActive?.stale ?? false}
        current={modelSwitchActive?.plan.current ?? []}
        next={modelSwitchActive?.plan.next ?? []}
        historyMessages={modelSwitchActive?.plan.historyMessages ?? 0}
        onContinue={() => settleModelSwitch("continue")}
        onFreshStart={() => settleModelSwitch("fresh")}
        onCancel={() => settleModelSwitch("cancel")}
      />
    </div>
  );
}
