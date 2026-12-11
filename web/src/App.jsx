import React, { useEffect, useReducer, useRef, useState } from "react"
import Form from "@rjsf/core"
import validator from "@rjsf/validator-ajv8"
import { useHistory } from "./useHistory"

const GREY_CLASS = "grey"
const continuation = (code) => code.split("\n").map((l, i) => (i ? "   ...: " + l : l)).join("\n")
const MODEL_STREAMS = ["stdout", "stderr", "result"]

function reducer(s, ev) {
  switch (ev.ev) {
    case "snapshot": return { ...s, items: ev.items, status: ev.status }
    case "status": return { ...s, status: ev }
    case "item": {
      const i = s.items.findIndex((x) => x.id === ev.item.id)
      const items = s.items.slice()
      if (i >= 0) items[i] = ev.item; else items.push(ev.item)
      return { ...s, items }
    }
    case "append": {
      const items = s.items.map((it) => {
        if (it.id !== ev.id) return it
        const chunks = it.chunks.map((c) => c.slice())
        const last = chunks[chunks.length - 1]
        if (last && last[0] === ev.stream) last[1] += ev.text; else chunks.push([ev.stream, ev.text])
        return { ...it, chunks }
      })
      return { ...s, items }
    }
    case "reset": return { ...s, items: [] }
    case "error": return { ...s, error: ev.message }
    default: return s
  }
}

function Output({ it, grey, answers }) {
  if (it.lines) return it.lines.map((l, i) => <span key={i} className={(grey || !l.kept ? GREY_CLASS + " " : "") + (l.stream === "stderr" ? "stderr" : "")}>{l.text}</span>)
  return it.chunks.filter((c) => MODEL_STREAMS.includes(c[0])).map((c, i) => <span key={i} className={c[0] === "stderr" ? "stderr" : c[0] === "result" && answers.some((a) => c[1].includes(a)) ? "answer" : ""}>{c[1]}</span>)
}

function History({ items }) {
  const ref = useRef(), stick = useRef(true)
  const answers = items.filter((i) => i.type === "ask" && i.answer).map((i) => i.answer)
  const lastBar = items.reduce((a, it, i) => (it.type === "bar" ? i : a), -1)
  useEffect(() => { if (stick.current) ref.current.scrollTop = ref.current.scrollHeight })
  return (
    <div className="history" ref={ref} onScroll={(e) => { const d = e.target; stick.current = d.scrollHeight - d.scrollTop - d.clientHeight < 40 }}>
      {items.map((it, idx) => {
        const grey = idx < lastBar ? GREY_CLASS : ""
        if (it.type === "cell") {
          const out = it.chunks.map((c) => c[1]).join("")
          return <div key={it.id} className={grey}>{it.prompt + (it.kind === "python" ? continuation(it.code) : it.code) + "\n"}<Output it={it} grey={!!grey} answers={answers} />{out && !out.endsWith("\n") ? "\n" : ""}{"\n"}</div>
        }
        if (it.type === "tell") return <div key={it.id} className={"tell " + grey}>{"human.tell: " + it.text + "\n\n"}</div>
        if (it.type === "notice") return <div key={it.id} className={"notice " + grey}>{it.text + "\n"}</div>
        if (it.type === "bar") return <div key={it.id}><hr className="clear" />{it.preamble.map((p, i) => <div key={i}>{p.prompt + continuation(p.code) + "\n" + p.chunks.filter((c) => MODEL_STREAMS.includes(c[0])).map((c) => c[1]).join("") + "\n"}</div>)}</div>
        return null
      })}
    </div>
  )
}

function Elapsed({ since }) {
  const [, tick] = useState(0)
  useEffect(() => { const t = setInterval(() => tick((x) => x + 1), 1000); return () => clearInterval(t) }, [])
  const s = Math.max(0, Math.floor(Date.now() / 1000 - since))
  return <>{String(Math.floor(s / 60)).padStart(2, "0")}:{String(s % 60).padStart(2, "0")}</>
}

function Sidebar({ st, minimized, openAsk, send, onSettings, onExit }) {
  const u = st.usage, f = st.facts
  const running = ["LLM", "Python", "pdb"].includes(st.state)
  return (
    <div className="sidebar">
      <h4>state</h4>
      <div>{st.state}{st.label ? " (" + st.label + ")" : ""} <Elapsed since={st.since} /></div>
      {running && <button onClick={() => send({ cmd: "pause" })}>Cancel</button>}
      <h4>usage (tokens)</h4>
      <div>model {st.model}</div>
      <div>last in {u.last.input} / cached {u.last.cached} / out {u.last.output}</div>
      <div>total in {u.total.input} / out {u.total.output}</div>
      <div>context {Math.round(u.context_tokens / 1000)}k / H {Math.round(st.H / 1000)}k</div>
      <div className="bar"><div style={{ width: Math.min(100, (100 * u.context_tokens) / st.H) + "%" }} /></div>
      <div>compactions: {u.compactions}</div>
      <h4>session</h4>
      <div>In [{f.n}] · epoch {f.epoch}</div>
      <div>softtimeout {f.softtimeout} · network {f.network}</div>
      {minimized.length > 0 && <><h4>minimized asks</h4>{st.asks.filter((a) => minimized.includes(a.id)).map((a) => <div key={a.id}><button onClick={() => openAsk(a.id)}>{a.prompt.slice(0, 28)}</button></div>)}</>}
      <h4>&nbsp;</h4>
      <button onClick={onSettings}>Settings</button>
      <button className="danger" onClick={onExit}>Exit</button>
    </div>
  )
}

function ExitCard({ send, cancel }) {
  const key = (e) => {
    const k = e.key.toLowerCase()
    if (e.key === "Escape") cancel()
    else if (e.ctrlKey && k === "c") { e.preventDefault(); send({ cmd: "exit" }) }
    else if (k === "e") send({ cmd: "exit" })
    else if (k === "n") { send({ cmd: "new_session" }); cancel() }
  }
  return (
    <div className="card" tabIndex={0} autoFocus onKeyDown={key} ref={(el) => el && el.focus()}>
      Exit <button className="danger" onClick={() => send({ cmd: "exit" })}>(E)</button> the entire program or new session <button onClick={() => { send({ cmd: "new_session" }); cancel() }}>(N)</button> <button onClick={cancel}>Cancel (ESC)</button>
    </div>
  )
}

function PauseCard({ st, send }) {
  const [step, setStep] = useState("choose"), [kind, setKind] = useState(null), [msg, setMsg] = useState(""), h = useHistory("ask")
  const sendMsg = () => { h.commit(msg); send({ cmd: "interrupt", kind, message: msg }) }
  const key = (e) => {
    if (e.key === "Escape") send({ cmd: "resume" })
    else if (step === "choose") { const k = e.key.toLowerCase(); if (k === "i") pick("immediate"); else if (k === "e") pick("deferred"); else if (k === "p") python(); else if (k === "d") send({ cmd: "debug" }) }
    else if (step === "when") { const k = e.key.toLowerCase(); if (k === "i") send({ cmd: "begin_python", immediate: true }); else if (k === "e") send({ cmd: "begin_python", immediate: false }) }
  }
  const pick = (k) => { setKind(k); setStep("msg") }
  const python = () => (st.running ? setStep("when") : send({ cmd: "begin_python", immediate: true }))
  return (
    <div className="card" tabIndex={0} autoFocus onKeyDown={key} ref={(el) => el && step !== "msg" && el.focus()}>
      {step === "choose" && <>Interrupt immediately <button onClick={() => pick("immediate")}>(I)</button> / at end of turn <button onClick={() => pick("deferred")}>(E)</button> / run Python <button onClick={python}>(P)</button> / Debug <button onClick={() => send({ cmd: "debug" })}>(D)</button> <button onClick={() => send({ cmd: "resume" })}>Cancel (ESC)</button></>}
      {step === "when" && <>Start Python immediately <button onClick={() => send({ cmd: "begin_python", immediate: true })}>(I)</button> / at end of turn <button onClick={() => send({ cmd: "begin_python", immediate: false })}>(E)</button></>}
      {step === "msg" && <><div>Message to the model ({kind === "immediate" ? "now" : "at the next cell"}):</div>
        {h.bar}<textarea autoFocus rows={3} value={msg} onChange={(e) => setMsg(e.target.value)} onKeyDown={(e) => { e.stopPropagation(); if (h.key(e, msg, setMsg)) return; if (e.key === "Escape") send({ cmd: "resume" }); if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMsg() } }} />
        <button onClick={sendMsg}>Send</button></>}
    </div>
  )
}

function AskCard({ ask, send, minimize }) {
  const [text, setText] = useState(""), h = useHistory("ask")
  const go = () => { h.commit(text); send({ cmd: "answer", id: ask.id, text }); setText("") }
  return (
    <div className="card">
      <span className="min" onClick={minimize}>—</span>
      <div className="ask">{ask.prompt}</div>
      {h.bar}<textarea autoFocus rows={3} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (h.key(e, text, setText)) return; if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); go() } }} />
      <button onClick={go}>Send</button>
    </div>
  )
}

function PythonCard({ st, send, token }) {
  const [text, setText] = useState(""), h = useHistory("python")
  const busy = st.running
  const run = async () => {
    if (!text.trim()) return
    const r = await fetch("/api/check_complete", { method: "POST", body: JSON.stringify({ code: text }) }).then((x) => x.json())
    if (r.status === "incomplete") setText(text + "\n" + " ".repeat(r.indent)); else { h.commit(text); send({ cmd: "run_python", code: text }); setText("") }
  }
  return (
    <div className="card" onKeyDown={(e) => { if (e.key === "Escape") send({ cmd: "end_python" }); if (e.key === "c" && e.ctrlKey && busy) send({ cmd: "interrupt_cell" }) }}>
      <div>Python mode — Enter runs (multi-line like IPython), ESC hands control back to the model. <button onClick={() => send({ cmd: "end_python" })}>Leave</button></div>
      <div>In [{st.facts.n}]:</div>
      {h.bar}<textarea autoFocus rows={3} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (h.key(e, text, setText)) return; if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); run() } }} />
      {busy && <button className="danger" onClick={() => send({ cmd: "interrupt_cell" })}>Interrupt cell</button>}
    </div>
  )
}

function DebugCard({ send }) {
  const [text, setText] = useState("")
  const go = () => { send({ cmd: "debug_input", line: text }); setText("") }
  return (
    <div className="card" onKeyDown={(e) => { if (e.key === "Escape") send({ cmd: "end_debug" }) }}>
      <div>Debugger — Enter sends a pdb command, ESC continues and hands control back. <button onClick={() => send({ cmd: "end_debug" })}>Continue (ESC)</button></div>
      <div>ipdb&gt;</div>
      <textarea autoFocus rows={1} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); go() } }} />
    </div>
  )
}

function ModelWidget({ value, onChange }) {
  const [models, setModels] = useState([])
  useEffect(() => { fetch("/api/models").then((r) => r.json()).then(setModels).catch(() => {}) }, [])
  return <><input list="models" value={value || ""} onChange={(e) => onChange(e.target.value)} /><datalist id="models">{models.map((m) => <option key={m} value={m} />)}</datalist></>
}

function Settings({ onClose }) {
  const [bundle, setBundle] = useState(null), [err, setErr] = useState("")
  useEffect(() => { fetch("/api/settings").then((r) => r.json()).then(setBundle) }, [])
  const submit = async ({ formData }) => {
    const r = await fetch("/api/settings", { method: "POST", body: JSON.stringify(formData) })
    if (r.ok) { setBundle(await r.json()); setErr(""); onClose() } else setErr((await r.json()).error)
  }
  return (
    <div className="modal"><div>
      <h3>Settings <button onClick={onClose}>Close</button></h3>
      <p>Applied immediately. Secrets stay empty unless you type a new value. The preamble and system prompt apply at the next kernel restart or new().</p>
      {err && <pre className="err">{err}</pre>}
      {bundle && <Form schema={bundle.schema} uiSchema={bundle.uiSchema} formData={bundle.formData} validator={validator} widgets={{ ModelWidget }} onSubmit={submit} />}
    </div></div>
  )
}

export default function App() {
  const [s, dispatch] = useReducer(reducer, { items: [], status: null, error: "" })
  const wsRef = useRef(), [minimized, setMin] = useState([]), [settings, setSettings] = useState(false), [exiting, setExiting] = useState(false), [openId, setOpenId] = useState(null)
  useEffect(() => {
    let ws, closed = false
    const connect = () => {
      ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws")
      ws.onmessage = (m) => dispatch(JSON.parse(m.data))
      ws.onclose = () => { if (!closed) setTimeout(connect, 1000) }   // reload or reconnect: the view is rebuilt from the snapshot
      wsRef.current = ws
    }
    connect()
    return () => { closed = true; ws.close() }
  }, [])
  const send = (o) => wsRef.current && wsRef.current.readyState === 1 && wsRef.current.send(JSON.stringify(o))
  useEffect(() => {
    const h = (e) => {
      if (e.ctrlKey && e.key === "c" && !String(window.getSelection()).length) {
        e.preventDefault()
        if (exiting) send({ cmd: "exit" })
        else if (s.status?.pause_open) setExiting(true)   // second Ctrl-C
        else if (!s.status?.python_mode) send({ cmd: "pause" })
      }
    }
    window.addEventListener("keydown", h); return () => window.removeEventListener("keydown", h)
  })
  const st = s.status
  const needsModel = st && !st.model && !settings
  useEffect(() => { if (needsModel) setSettings(true) }, [needsModel])   // unconfigured: open Settings
  if (!st) return <div style={{ padding: 20 }}>connecting …</div>
  const visible = st.asks.filter((a) => !minimized.includes(a.id))
  const ask = visible.find((a) => a.id === openId) || visible[0]
  return (
    <div className="app">
      <Sidebar st={st} minimized={minimized} openAsk={(id) => { setMin(minimized.filter((x) => x !== id)); setOpenId(id) }} send={send} onSettings={() => setSettings(true)} onExit={() => setExiting(true)} />
      <div className="main">
        <History items={s.items} />
        <div className="cards">
          {s.error && <div className="err">{s.error}</div>}
          {st.login_url && <div className="card">Login required. <a href={st.login_url} target="_blank" rel="noreferrer"><button>Log in</button></a></div>}
          {st.decision && <div className="card"><div className="err">{st.decision.error}</div>
            <button onClick={() => send({ cmd: "choose", choice: "retry" })}>Retry</button>
            <button onClick={() => setSettings(true)}>Switch model…</button>
            <button className="danger" onClick={() => send({ cmd: "choose", choice: "exit" })}>Exit</button></div>}
          {exiting && <ExitCard send={send} cancel={() => setExiting(false)} />}
          {st.pause_open && !exiting && <PauseCard st={st} send={send} />}
          {st.debug_mode && <DebugCard send={send} />}
          {st.python_mode && !st.debug_mode && <PythonCard st={st} send={send} />}
          {ask && <div style={{ display: st.pause_open ? "none" : "block" }}><AskCard key={ask.id} ask={ask} send={send} minimize={() => setMin([...minimized, ask.id])} /></div>}
        </div>
      </div>
      {settings && <Settings onClose={() => setSettings(false)} />}
    </div>
  )
}
