import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  ArrowUp,
  ArrowUpRight,
  CalendarDays,
  Check,
  ChevronLeft,
  ChevronRight,
  Clock3,
  MapPin,
  MessageSquare,
  Plus,
  Sparkles,
  Users,
  X,
  PanelLeftClose,
} from "lucide-react";
import "./style.css";
import ReactMarkdown from "react-markdown";

type Event = {
  id: string;
  version: number;
  title: string;
  start_at: string;
  end_at: string;
  participants: string[];
  location: string;
  notes: string;
  default_duration?: boolean;
};
type Undoable = { operation_id: string; action: string; targets: Event[] };
type Operation = {
  options?: Array<{ start_at: string; end_at: string }>;
  selected?: boolean;
  operation_id: string;
  confirmation_token: string;
  action: string;
  needs_confirmation: boolean;
  historical: boolean;
  targets: Event[];
  proposed: Event | null;
  conflicts: Event[];
};
type Message = {
  role: string;
  content: string;
  cards?: Event[];
  trace?: {
    tool: string;
    status: string;
    duration_ms?: number;
    error_code?: string;
  }[];
  run?: Run;
};
type Run = {
  request_id: string;
  state: string;
  stop_reason: string;
  model_calls: number;
  tool_calls: number;
  duration_ms: number;
  harness_version: string;
  limits: {
    max_model_calls: number;
    max_tool_calls: number;
    max_writes: number;
  };
  committed_operations: number;
};
type Result = {
  reply: string;
  event_cards?: Event[];
  pending_operation?: Operation | null;
  trace?: Message["trace"];
  run?: Run;
};
const reviewMode =
  new URLSearchParams(window.location.search).get("debug") === "1";

async function api<T>(url: string, body?: unknown): Promise<T> {
  const response = await fetch(
    "/api" + url,
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
  );
  const data = await response.json();
  if (!response.ok)
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : "请求失败，请检查服务状态",
    );
  return data;
}
const dateKey = (date: Date, zone: string) =>
  new Intl.DateTimeFormat("en-CA", {
    timeZone: zone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
const dayLabel = (day: string) =>
  new Date(day + "T12:00:00").toLocaleDateString("zh-CN", {
    year: "numeric",
    month: "long",
    day: "numeric",
    weekday: "long",
  });
const time = (value: string, zone: string) =>
  new Date(value).toLocaleTimeString("zh-CN", {
    timeZone: zone,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
const dayTime = (value: string, zone: string) =>
  new Date(value).toLocaleString("zh-CN", {
    timeZone: zone,
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });

function App() {
  const [cid, setCid] = useState(""),
    [messages, setMessages] = useState<Message[]>([]),
    [input, setInput] = useState("");
  const [zone, setZone] = useState("Asia/Shanghai"),
    [configured, setConfigured] = useState(false),
    [online, setOnline] = useState(false);
  const [day, setDay] = useState(dateKey(new Date(), "Asia/Shanghai")),
    [events, setEvents] = useState<Event[]>([]);
  const [pending, setPending] = useState<Operation | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const [tab, setTab] = useState<"chat" | "agenda">("chat"),
    [loaded, setLoaded] = useState(false),
    [more, setMore] = useState(false),
    [cursor, setCursor] = useState(0);
  const end = useRef<HTMLDivElement>(null),
    textarea = useRef<HTMLTextAreaElement>(null);
  const inFlight = useRef(false);
  const [undoable, setUndoable] = useState<Undoable | null>(null);
  const [mode, setMode] = useState(
    () => localStorage.getItem("shixu-mode") || "auto",
  );
  const [preferred, setPreferred] = useState(
    () => localStorage.getItem("shixu-window") || "any",
  );
  const [progress, setProgress] = useState("");
  const [activeRequest, setActiveRequest] = useState("");
  useEffect(() => {
    if (!activeRequest) return;
    let active = true;
    const timer = setInterval(async () => {
      try {
        const data = await api<{
          events: { kind: string; tool?: string; model_call?: number }[];
        }>("/requests/" + activeRequest + "/trace");
        if (!active) return;
        const last = data.events.at(-1);
        const labels: Record<string, string> = {
          search_events: "查询日程",
          get_event: "核对日程",
          prepare_change: "检查冲突",
          commit_change: "提交变更",
          propose_reschedule: "筛选候选时段",
          find_free_slots: "查找空闲时间",
        };
        const count = data.events.filter(
          (e) => e.kind === "tool_finished",
        ).length;
        setProgress(
          (last?.tool ? labels[last.tool] || "检查操作" : "正在处理你的请求") +
            " · 已执行 " +
            count +
            " 次工具调用",
        );
      } catch {
        /* Short requests can finish before polling begins. */
      }
    }, 1500);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [activeRequest]);
  async function syncActions() {
    const r = await api<{
      pending_operation: Operation | null;
      undoable: Undoable | null;
    }>("/conversations/" + cid);
    setPending(r.pending_operation);
    setUndoable(r.undoable);
  }
  async function act(index?: number) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    try {
      if (index !== undefined && pending) {
        const next = await api<Operation>(
          "/operations/" + pending.operation_id + "/choose",
          {
            conversation_id: cid,
            confirmation_token: pending.confirmation_token,
            index,
          },
        );
        setPending(next);
        setMessages((m) => [
          ...m,
          { role: "assistant", content: "已选定时段，等待确认改期。" },
        ]);
      } else if (undoable) {
        const r = await api<{ reply: string; events: Event[] }>(
          "/conversations/" +
            cid +
            "/operations/" +
            undoable.operation_id +
            "/undo",
          {},
        );
        setMessages((m) => [...m, { role: "assistant", content: r.reply }]);
        setDay(dateKey(new Date(r.events[0].start_at), zone));
        await refresh();
        await syncActions();
      }
    } catch (e) {
      setError((e as Error).message);
      await syncActions().catch(() => {});
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  const selectedDay = useRef(day),
    agendaRequest = useRef(0);
  selectedDay.current = day;
  const [failed, setFailed] = useState<{
    request_id: string;
    text: string;
  } | null>(null);

  async function refresh(
    selected = selectedDay.current,
    append = false,
    offset = 0,
  ) {
    const sequence = ++agendaRequest.current;
    const r = await api<{ events: Event[]; has_more: boolean }>(
      "/events?day=" + selected + "&cursor=" + offset,
    );
    if (selected !== selectedDay.current || sequence !== agendaRequest.current)
      return;
    setEvents(append ? (prev) => [...prev, ...r.events] : r.events);
    setCursor(offset + 20);
    setMore(r.has_more);
  }
  async function newChat() {
    if (inFlight.current) return;
    try {
      const r = await api<{ id: string }>("/conversations", {});
      localStorage.setItem("shixu-conversation", r.id);
      setCid(r.id);
      setUndoable(null);
      setMessages([]);
      setPending(null);
      setError("");
      setFailed(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }
  useEffect(() => {
    void (async () => {
      try {
        const h = await api<{ timezone: string; llm_configured: boolean }>(
          "/health",
        );
        setZone(h.timezone);
        setConfigured(h.llm_configured);
        setOnline(true);
        setDay(dateKey(new Date(), h.timezone));
        const saved = localStorage.getItem("shixu-conversation");
        if (saved) {
          try {
            const r = await api<{
              messages: Message[];
              undoable: Undoable | null;
              running: string | null;
              pending_operation: Operation | null;
            }>("/conversations/" + saved);
            setCid(saved);
            setMessages(r.messages);
            setUndoable(r.undoable);
            setPending(r.pending_operation);
            if (r.running) void resume(saved, r.running);
          } catch {
            await newChat();
          }
        } else await newChat();
      } catch (e) {
        setError((e as Error).message);
      } finally {
        setLoaded(true);
      }
    })();
  }, []);
  useEffect(() => {
    if (loaded) void refresh().catch((e) => setError(e.message));
  }, [day, loaded, zone]);
  useEffect(() => {
    end.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy, pending]);

  async function resume(conversation: string, rid: string) {
    inFlight.current = true;
    setBusy(true);
    setActiveRequest(rid);
    try {
      for (let attempt = 0; attempt < 130; attempt++) {
        const status = await api<{ status: string; response: Result | null }>(
          "/requests/" + rid,
        );
        if (status.status === "done") {
          const snapshot = await api<{
            messages: Message[];
            pending_operation: Operation | null;
            undoable: Undoable | null;
          }>("/conversations/" + conversation);
          setMessages(snapshot.messages);
          setPending(snapshot.pending_operation);
          setUndoable(snapshot.undoable);
          if (!snapshot.messages.at(-1)?.run && status.response)
            setError(status.response.reply);
          await refresh();
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
      setError("请求仍在处理，请刷新查看进度。");
    } catch {
      setError("无法读取原请求状态，请刷新核对日程。");
    } finally {
      setActiveRequest("");
      setBusy(false);
      inFlight.current = false;
      setProgress("");
    }
  }
  async function send(text = input, retry = false) {
    if (!text.trim() || !cid || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    setTab("chat");
    const request =
      retry && failed
        ? failed
        : {
            request_id: crypto.randomUUID(),
            text: text.trim(),
            read_only: mode === "read",
            confirm_writes: mode === "confirm",
            preferred_window: preferred,
          };
    setActiveRequest(request.request_id);
    setProgress("");
    if (!retry) {
      setMessages((m) => [...m, { role: "user", content: request.text }]);
      setInput("");
    }
    try {
      let r: Result;
      try {
        r = await api<Result>("/conversations/" + cid + "/messages", request);
      } catch (original) {
        // Recover an already completed request before offering a retry with the same ID.
        const status = await api<{ status: string; response: Result | null }>(
          "/requests/" + request.request_id,
        ).catch(() => null);
        if (status?.status === "running") {
          await resume(cid, request.request_id);
          return;
        }
        if (status?.response) r = status.response;
        else throw original;
      }
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content: r.reply,
          cards: r.event_cards,
          trace: r.trace,
          run: r.run,
        },
      ]);
      setPending(r.pending_operation || null);
      setFailed(null);
      await Promise.all([refresh(), syncActions()]).catch(() =>
        setError("回复已收到，列表刷新失败，请刷新页面核对。"),
      );
    } catch (e) {
      setError((e as Error).message);
      setFailed(request);
    } finally {
      setBusy(false);
      inFlight.current = false;
      setActiveRequest("");
      setProgress("");
      textarea.current?.focus();
    }
  }
  async function resolve(confirm: boolean) {
    if (!pending || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    try {
      if (confirm) {
        const r = await api<Result>(
          "/operations/" + pending.operation_id + "/confirm",
          {
            conversation_id: cid,
            confirmation_token: pending.confirmation_token,
          },
        );
        setMessages((m) => [...m, { role: "assistant", content: r.reply }]);
        setPending(r.pending_operation || null);
      } else {
        await api(
          "/conversations/" +
            cid +
            "/operations/" +
            pending.operation_id +
            "/cancel",
          {},
        );
        setPending(null);
        setMessages((m) => [
          ...m,
          { role: "assistant", content: "已取消待确认操作，日程未改变。" },
        ]);
      }
      await Promise.all([refresh(), syncActions()]);
    } catch (e) {
      await syncActions().catch(() => {});
      setError((e as Error).message);
    } finally {
      setBusy(false);
      inFlight.current = false;
    }
  }
  const shift = (n: number) => {
    const d = new Date(day + "T12:00:00");
    d.setDate(d.getDate() + n);
    setDay(
      `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`,
    );
  };
  const examples = [
    ["安排一件事", "明天下午3点和老王在会议室A开会", CalendarDays],
    ["看看我的日程", "这周我有哪些安排？", Clock3],
    ["灵活调整计划", "把和老王的会改到后天上午10点", Sparkles],
  ] as const;

  return (
    <div className="shell">
      <aside className="sidebar">
        <a href="/" className="brand">
          <span className="brand-icon">
            <CalendarDays size={21} />
          </span>
          时序<span className="brand-en">SHIXU</span>
        </a>
        <button className="new-chat" onClick={newChat} disabled={busy}>
          <Plus size={17} />
          新建对话
        </button>
        <div className="nav-label">工作空间</div>
        <button
          className={"nav-item " + (tab === "chat" ? "active" : "")}
          onClick={() => setTab("chat")}
        >
          <MessageSquare size={17} />
          日程助手
          <span className="tiny-dot" />
        </button>
        <button
          className={"nav-item " + (tab === "agenda" ? "active" : "")}
          onClick={() => setTab("agenda")}
        >
          <CalendarDays size={17} />
          我的日程
        </button>
        <div className="sidebar-note">
          <span className="small-spark">✦</span>
          <p>把时间留给重要的事</p>
          <small>用一句话，理顺每一天。</small>
        </div>
        <div className="profile">
          <span className="avatar">我</span>
          <div>
            个人空间<small>本地存储 · 私享日程</small>
          </div>
          <PanelLeftClose size={16} />
        </div>
      </aside>
      <main className={"workspace view-" + tab}>
        <header className="topbar">
          <div>
            <span className="breadcrumb">工作空间</span>
            <span className="slash">/</span>日程助手
            <span className="beta">BETA</span>
          </div>
          <div className="service">
            <i className={online && configured ? "green" : ""} />
            {online ? (configured ? "Agent 已就绪" : "待配置模型") : "连接中"}
            <span className="zone">{zone}</span>
          </div>
        </header>
        <div className="mobile-tabs">
          <button onClick={() => setTab("chat")}>对话</button>
          <button onClick={() => setTab("agenda")}>日程</button>
        </div>
        <div className="panels">
          <section className="chat-panel" aria-label="日程助手对话">
            <div className="chat-heading">
              <div className="assistant-mark">
                <Sparkles size={19} />
              </div>
              <div>
                <h1>日程助手</h1>
                <p>理解你的安排，也理解计划的变化</p>
              </div>
              <span className="multi">多轮对话</span>
            </div>
            <div className="conversation" aria-live="polite">
              {messages.length === 0 ? (
                <div className="welcome">
                  <div className="welcome-symbol">
                    <Sparkles size={31} />
                    <span />
                  </div>
                  <div className="eyebrow">YOUR TIME, WELL ARRANGED</div>
                  <h2>让安排，自然发生。</h2>
                  <p>
                    不必填写表单，把计划告诉我。
                    <br />
                    添加、查询或调整日程，从一句话开始。
                  </p>
                  <div className="examples">
                    {examples.map(([title, text, Icon]) => (
                      <button
                        key={title}
                        onClick={() => {
                          setInput(text);
                          textarea.current?.focus();
                        }}
                      >
                        <span className="example-icon">
                          <Icon size={18} />
                        </span>
                        <span>
                          <strong>{title}</strong>
                          <small>{text}</small>
                        </span>
                        <ArrowUpRight size={16} />
                      </button>
                    ))}
                  </div>
                  <div className="welcome-tip">
                    <Check size={13} /> 自动检查时间冲突
                    <span />
                    支持连续对话
                  </div>
                </div>
              ) : (
                messages.map((m, i) => (
                  <div key={i} className={"message " + m.role}>
                    <span className={"message-avatar " + m.role}>
                      {m.role === "user" ? "我" : <Sparkles size={16} />}
                    </span>
                    <div className="message-body">
                      <div className="message-name">
                        {m.role === "user" ? "你" : "时序助手"}
                      </div>
                      <div className="bubble">
                        {m.role === "assistant" ? (
                          <ReactMarkdown>{m.content}</ReactMarkdown>
                        ) : (
                          m.content
                        )}
                      </div>
                      {m.cards?.length ? (
                        <div className="result-cards">
                          {m.cards.map((e, n) => (
                            <div key={e.id}>
                              <span>{n + 1}</span>
                              <div>
                                <strong>{e.title}</strong>
                                <small>
                                  {dayTime(e.start_at, zone)} ·{" "}
                                  {e.location || "未指定地点"}
                                  {e.participants.length
                                    ? " · " + e.participants.join("、")
                                    : ""}
                                </small>
                              </div>
                            </div>
                          ))}
                        </div>
                      ) : null}
                      {reviewMode && m.run && (
                        <details className="run-evidence">
                          <summary>执行证据</summary>
                          <dl>
                            <dt>状态 / 停止原因</dt>
                            <dd>
                              {m.run.state} / {m.run.stop_reason}
                            </dd>
                            <dt>模型 / 工具调用</dt>
                            <dd>
                              {m.run.model_calls} /{" "}
                              {m.run.limits.max_model_calls}，{m.run.tool_calls}{" "}
                              / {m.run.limits.max_tool_calls}
                            </dd>
                            <dt>已提交 / 写入预算</dt>
                            <dd>
                              {m.run.committed_operations} /{" "}
                              {m.run.limits.max_writes}
                            </dd>
                            <dt>总耗时</dt>
                            <dd>{m.run.duration_ms} ms</dd>
                          </dl>
                          <ol>
                            {m.trace?.map((t, n) => (
                              <li key={n}>
                                {t.tool} · {t.status} · {t.duration_ms ?? 0} ms{" "}
                                {t.error_code ?? ""}
                              </li>
                            ))}
                          </ol>
                          <a
                            href={
                              "/api/requests/" + m.run.request_id + "/trace"
                            }
                            target="_blank"
                            rel="noreferrer"
                          >
                            查看完整执行记录
                          </a>
                        </details>
                      )}
                    </div>
                  </div>
                ))
              )}
              {busy && (
                <div className="thinking">
                  <Sparkles size={16} />
                  <span>
                    {progress || "正在理解安排、检查日程"}
                    <span className="dots">…</span>
                  </span>
                </div>
              )}
              {pending && (
                <div className="confirmation">
                  <div className="confirmation-title">
                    {pending.options
                      ? "选择改期时段"
                      : pending.selected
                        ? "确认改期"
                        : pending.conflicts.length
                          ? "发现时间冲突"
                          : pending.historical
                            ? "这是一个过去的时间"
                            : "请核对待执行操作"}
                  </div>
                  <p>
                    {pending.options
                      ? "选择时段后再确认，原日程会保留到提交成功。"
                      : pending.action.includes("delete")
                        ? "以下日程将被删除。"
                        : "确认后将保存此安排。"}
                    {pending.conflicts.length > 0 ? "继续将允许日程重叠。" : ""}
                  </p>
                  {(pending.proposed
                    ? [pending.proposed]
                    : pending.targets
                  ).map((e) => (
                    <div className="confirmation-event" key={e.id}>
                      <strong>{e.title}</strong>
                      <span>
                        {dayTime(e.start_at, zone)} – {dayTime(e.end_at, zone)}
                      </span>
                      <small>
                        {e.location} {e.participants.join("、")}
                        {e.default_duration ? " · 默认时长60分钟" : ""}
                      </small>
                    </div>
                  ))}
                  {pending.conflicts.map((e) => (
                    <div className="conflict" key={e.id}>
                      冲突：{e.title} · {dayTime(e.start_at, zone)}–
                      {time(e.end_at, zone)}
                    </div>
                  ))}
                  {pending.options?.map((slot, index) => (
                    <button
                      className="slot-choice"
                      key={slot.start_at}
                      disabled={busy}
                      onClick={() => act(index)}
                    >
                      {index + 1}. {dayTime(slot.start_at, zone)} –{" "}
                      {time(slot.end_at, zone)} <ChevronRight size={15} />
                    </button>
                  ))}
                  <div className="confirm-actions">
                    {!pending.options && (
                      <button onClick={() => resolve(true)} disabled={busy}>
                        <Check size={14} />
                        确认执行
                      </button>
                    )}
                    <button onClick={() => resolve(false)} disabled={busy}>
                      <X size={14} />
                      取消
                    </button>
                  </div>
                  <small>操作10分钟内有效，执行前会再次检查变更。</small>
                </div>
              )}
              {!pending && undoable && (
                <details className="restore" key={undoable.operation_id}>
                  <summary>
                    撤销最近一次{undoable.action === "update" ? "修改" : "删除"}
                    （{undoable.targets.length} 项）
                  </summary>
                  {undoable.targets.map((e) => (
                    <p key={e.id}>
                      {dayTime(e.start_at, zone)} – {time(e.end_at, zone)}　
                      {e.title}　{e.location}
                    </p>
                  ))}
                  <button disabled={busy} onClick={() => act()}>
                    恢复以上日程
                  </button>
                </details>
              )}
              <div ref={end} />
            </div>
            <div className="composer-area">
              {error && (
                <div className="error" role="alert">
                  {error}
                  {failed && (
                    <button
                      onClick={() => send(failed.text, true)}
                      disabled={busy}
                    >
                      重试此请求
                    </button>
                  )}
                </div>
              )}
              {!configured && loaded && (
                <div className="config-note">
                  连接你的模型后即可对话：在后端配置 LLM_API_KEY 和 LLM_MODEL。
                </div>
              )}
              <form
                className="composer"
                onSubmit={(e) => {
                  e.preventDefault();
                  void send();
                }}
              >
                <textarea
                  ref={textarea}
                  aria-label="输入日程需求"
                  placeholder="告诉我你的安排，比如：明天下午3点开会…"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (
                      e.key === "Enter" &&
                      !e.shiftKey &&
                      !e.nativeEvent.isComposing
                    ) {
                      e.preventDefault();
                      void send();
                    }
                  }}
                  rows={2}
                  maxLength={8000}
                />
                <div className="composer-bottom">
                  <div className="controls">
                    <select
                      aria-label="操作权限"
                      value={mode}
                      disabled={busy}
                      onChange={(e) => {
                        setMode(e.target.value);
                        localStorage.setItem("shixu-mode", e.target.value);
                        setFailed(null);
                      }}
                    >
                      <option value="auto">常规模式</option>
                      <option value="read">仅查询</option>
                      <option value="confirm">写入前确认</option>
                    </select>
                    <select
                      aria-label="推荐时段偏好"
                      value={preferred}
                      disabled={busy}
                      onChange={(e) => {
                        setPreferred(e.target.value);
                        localStorage.setItem("shixu-window", e.target.value);
                      }}
                    >
                      <option value="any">时段不限</option>
                      <option value="morning">优先上午</option>
                      <option value="afternoon">优先下午</option>
                      <option value="evening">优先晚上</option>
                    </select>
                  </div>
                  <button
                    aria-label="发送消息"
                    disabled={busy || !input.trim() || !cid}
                  >
                    <ArrowUp size={19} />
                  </button>
                </div>
              </form>
              <p className="composer-hint">
                Enter 发送 · Shift + Enter 换行
                <span>重要操作请核对日程信息</span>
              </p>
            </div>
          </section>
          <aside className="agenda-panel" aria-label="我的日程">
            <div className="agenda-top">
              <h2>
                <CalendarDays size={18} />
                我的日程
              </h2>
              <span className="live-label">实时同步</span>
            </div>
            <div className="date-nav">
              <button aria-label="前一天" onClick={() => shift(-1)}>
                <ChevronLeft size={17} />
              </button>
              <label>
                {dayLabel(day)}
                <input
                  type="date"
                  aria-label="选择日期"
                  value={day}
                  onChange={(e) => {
                    if (e.target.value) setDay(e.target.value);
                  }}
                />
              </label>
              <button aria-label="后一天" onClick={() => shift(1)}>
                <ChevronRight size={17} />
              </button>
            </div>
            <div className="agenda-summary">
              <span>
                {events.length}
                {more ? "+" : ""}
                <small>项安排</small>
              </span>
              <button onClick={() => setDay(dateKey(new Date(), zone))}>
                回到今天
              </button>
            </div>
            <div className="agenda-events">
              {events.length ? (
                events.map((e, i) => (
                  <article className={"event-card color-" + (i % 3)} key={e.id}>
                    <div className="event-time">
                      <span>{time(e.start_at, zone)}</span>
                      <small>
                        {dateKey(new Date(e.start_at), zone) ===
                        dateKey(new Date(e.end_at), zone)
                          ? time(e.end_at, zone)
                          : dayTime(e.end_at, zone)}
                      </small>
                    </div>
                    <div className="event-info">
                      <h3>{e.title}</h3>
                      {e.location && (
                        <p>
                          <MapPin size={13} />
                          {e.location}
                        </p>
                      )}
                      {e.participants.length > 0 && (
                        <p>
                          <Users size={13} />
                          {e.participants.join("、")}
                        </p>
                      )}
                      {e.notes && <small>{e.notes}</small>}
                      <button
                        className="edit-link"
                        onClick={() => {
                          setInput(
                            `修改${dayTime(e.start_at, zone)}的「${e.title}」：`,
                          );
                          setTab("chat");
                          textarea.current?.focus();
                        }}
                      >
                        调整安排 <ArrowUpRight size={12} />
                      </button>
                    </div>
                  </article>
                ))
              ) : (
                <div className="empty-agenda">
                  <div>
                    <CalendarDays size={29} />
                    <span>
                      <Check size={12} />
                    </span>
                  </div>
                  <h3>留白，也是好安排</h3>
                  <p>
                    这一天还没有日程
                    <br />
                    在左侧告诉我你的第一个计划吧
                  </p>
                  <button
                    onClick={() => {
                      setTab("chat");
                      setInput(`${day}下午3点`);
                      textarea.current?.focus();
                    }}
                  >
                    <Plus size={14} />
                    安排一件事
                  </button>
                </div>
              )}
              {more && (
                <button
                  className="load-more"
                  onClick={() => refresh(day, true, cursor)}
                >
                  显示更多安排
                </button>
              )}
            </div>
            <div className="agenda-footer">
              <span>✦</span>
              <p>
                计划可以变，节奏由你掌握。
                <small>新增安排前，助手会自动检查时间冲突。</small>
              </p>
            </div>
          </aside>
        </div>
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
