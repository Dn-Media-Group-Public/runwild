import { useEffect, useRef, useState } from "react"

// Shell-style recall for a prompt textarea, backed by the host's shared store (/api/history/<kind>):
// ArrowUp/Down on the first/last line walk the entries, Ctrl-R searches backwards
// (Ctrl-R again: next older match, Enter accepts, Escape/Ctrl-G restores the text from before).
export function useHistory(kind) {
  const entries = useRef([]), idx = useRef(-1), draft = useRef("")      // idx -1 = the draft being typed
  const [search, setSearch] = useState(null)                            // null, or {q, saved, at}
  useEffect(() => { fetch("/api/history/" + kind).then((r) => r.json()).then((j) => { entries.current = j.entries }).catch(() => {}) }, [kind])

  const find = (q, from, setText) => {
    for (let i = Math.min(from, entries.current.length - 1); i >= 0; i--) {
      if (entries.current[i].includes(q)) { idx.current = i; setText(entries.current[i]); return i }
    }
    return -1
  }
  // returns true when it consumed the key event
  const key = (e, text, setText) => {
    if (e.isComposing) return false
    if (search) {
      const stop = () => e.preventDefault()
      if (e.key === "Escape" || (e.ctrlKey && e.key === "g")) { stop(); e.stopPropagation(); setText(search.saved); idx.current = -1; setSearch(null) }
      else if (e.key === "Enter") { stop(); setSearch(null) }
      else if (e.ctrlKey && e.key === "r") { stop(); const at = find(search.q, search.at - 1, setText); if (at >= 0) setSearch({ ...search, at }) }
      else if (e.key === "Backspace") { stop(); const q = search.q.slice(0, -1); const at = q ? find(q, entries.current.length - 1, setText) : -1; setSearch({ ...search, q, at: at < 0 ? search.at : at }) }
      else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey) { stop(); const q = search.q + e.key; const at = find(q, search.at, setText); setSearch({ ...search, q, at: at < 0 ? search.at : at }) }
      else setSearch(null)      // any other key ends the search, keeping what it found
      return e.key.length === 1 || ["Escape", "Enter", "Backspace"].includes(e.key) || (e.ctrlKey && ["r", "g"].includes(e.key))
    }
    if (e.ctrlKey && e.key === "r") { e.preventDefault(); setSearch({ q: "", saved: text, at: entries.current.length - 1 }); return true }
    const t = e.target
    if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || t.selectionStart !== t.selectionEnd) return false
    if (e.key === "ArrowUp" && !text.slice(0, t.selectionStart).includes("\n")) {
      if (idx.current < 0) { draft.current = text; idx.current = entries.current.length }
      if (idx.current > 0) { idx.current--; setText(entries.current[idx.current]) }
      e.preventDefault(); return true
    }
    if (e.key === "ArrowDown" && idx.current >= 0 && !text.slice(t.selectionEnd).includes("\n")) {
      idx.current++
      if (idx.current >= entries.current.length) { idx.current = -1; setText(draft.current) } else setText(entries.current[idx.current])
      e.preventDefault(); return true
    }
    return false
  }
  const commit = (text) => {
    idx.current = -1
    if (!text.trim()) return
    if (entries.current[entries.current.length - 1] !== text) entries.current.push(text)
    fetch("/api/history/" + kind, { method: "POST", body: JSON.stringify({ text }) }).catch(() => {})      // fire and forget
  }
  const bar = search && <div className="hist-search">(reverse-i-search)`{search.q}`</div>
  return { key, commit, bar }
}
