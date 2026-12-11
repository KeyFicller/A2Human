"use client"

import { useCallback, useEffect, useState } from "react"
import { useLocale } from "@/components/locale-provider"
import { ErrorNote, LoadingLine } from "@/components/status"
import { buttonVariants } from "@/components/ui/button"
import { api } from "@/lib/client"
import type { Agent, OrgMemory, OrgRun } from "@/lib/types"
import { cn } from "cn"

export default function OrgDashboardPage() {
  const { locale } = useLocale()
  const zh = locale === "zh"

  const [roster, setRoster] = useState<Agent[] | null>(null)
  const [runs, setRuns] = useState<OrgRun[] | null>(null)
  const [memories, setMemories] = useState<OrgMemory[] | null>(null)
  const [goal, setGoal] = useState("")
  const [submitting, setSubmitting] = useState(false)
  const [advancingId, setAdvancingId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const loadAll = useCallback(async () => {
    try {
      const [nextRoster, nextRuns, nextMemories] = await Promise.all([
        api<Agent[]>("/api/org/roster"),
        api<OrgRun[]>("/api/org/runs"),
        api<OrgMemory[]>("/api/org/memories"),
      ])
      setRoster(nextRoster)
      setRuns(nextRuns)
      setMemories(nextMemories)
      setError(null)
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to load org dashboard")
    }
  }, [])

  useEffect(() => {
    let alive = true
    const refresh = () => {
      Promise.all([
        api<Agent[]>("/api/org/roster"),
        api<OrgRun[]>("/api/org/runs"),
        api<OrgMemory[]>("/api/org/memories"),
      ])
        .then(([nextRoster, nextRuns, nextMemories]) => {
          if (!alive) return
          setRoster(nextRoster)
          setRuns(nextRuns)
          setMemories(nextMemories)
          setError(null)
        })
        .catch((caught: unknown) => {
          if (!alive) return
          setError(caught instanceof Error ? caught.message : "Failed to load org dashboard")
        })
    }
    refresh()
    const timer = window.setInterval(refresh, 5000)
    return () => {
      alive = false
      window.clearInterval(timer)
    }
  }, [])

  async function handleDispatch(event: React.FormEvent) {
    event.preventDefault()
    if (!goal.trim() || submitting) return
    setSubmitting(true)
    setError(null)
    try {
      await api<OrgRun>("/api/org/runs", { goal: goal.trim(), callerId: "org-console" })
      setGoal("")
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to start org run")
    } finally {
      setSubmitting(false)
    }
  }

  async function handleAdvance(runId: string) {
    setAdvancingId(runId)
    setError(null)
    try {
      await api<OrgRun>(`/api/org/runs/${runId}/advance`, {})
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to advance run")
    } finally {
      setAdvancingId(null)
    }
  }

  const bsOnline = (roster ?? []).filter((n) => n.available && (n.nodeType === "human_bs" || n.human)).length
  const csOnline = (roster ?? []).filter((n) => n.available && n.nodeType === "agent_cs").length
  const containedRuns = (runs ?? []).filter((r) => r.dagPlan?.containedByMemory).length

  return (
    <div className="space-y-10">
      <header className="space-y-3">
        <p className="font-mono text-[11px] tracking-[0.22em] text-stamp">A2HUMAN ORG · HYBRID NETWORK</p>
        <h1 className="font-serif text-4xl tracking-tight md:text-5xl">
          {zh ? "人机混编组织控制台" : "Hybrid Human-Agent Organization"}
        </h1>
        <p className="max-w-2xl text-sm leading-7 text-muted-foreground">
          {zh
            ? "Server 常驻 Org Manager Agent 统一调度 BS 网页上工人类与 CS 端接入的 Personal Agent，执行 1 对多任务拆解、SLA 超时重路由与组织共同记忆沉淀。"
            : "The server-resident Org Manager Agent coordinates BS on-duty humans and CS Personal Agents via 1-to-Many DAG fan-out, SLA rerouting, and shared organizational memory."}
        </p>
      </header>

      <section className="grid gap-3 sm:grid-cols-4">
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "BS 网页人类在线" : "BS HUMANS ON DUTY"}</p>
          <p className="mt-2 font-serif text-3xl">{bsOnline}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "CS 个人代理在线" : "CS AGENTS ONLINE"}</p>
          <p className="mt-2 font-serif text-3xl">{csOnline}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "共同记忆条目" : "SHARED MEMORIES"}</p>
          <p className="mt-2 font-serif text-3xl">{memories?.length ?? 0}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "记忆直接闭环" : "MEMORY CONTAINED"}</p>
          <p className="mt-2 font-serif text-3xl">{containedRuns}</p>
        </div>
      </section>

      <section className="sheet p-5">
        <h2 className="font-serif text-2xl">{zh ? "发起 1 对多组织任务" : "Dispatch 1-to-Many Org Task"}</h2>
        <form onSubmit={handleDispatch} className="mt-4 flex flex-col gap-3 sm:flex-row">
          <input
            type="text"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder={zh ? "输入需要组织协同处理的复杂目标..." : "Describe a complex goal for the hybrid organization..."}
            className="min-w-0 flex-1 rounded-md border border-[#d9d0c0] bg-paper px-3 py-2 text-sm outline-none focus:border-ink"
          />
          <button type="submit" disabled={submitting || !goal.trim()} className={cn(buttonVariants({ size: "lg" }), "h-10 px-5")}>
            {submitting ? (zh ? "派发中..." : "Dispatching...") : zh ? "提交给中枢 Agent" : "Run Org Manager"}
          </button>
        </form>
        {error ? <div className="mt-3"><ErrorNote text={error} /></div> : null}
      </section>

      <section className="grid gap-6 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,0.8fr)]">
        <div className="space-y-4">
          <h2 className="font-serif text-2xl">{zh ? "1 对多协同任务流" : "1-to-Many Org Runs"}</h2>
          {!runs ? <LoadingLine text={zh ? "加载任务流..." : "Loading runs..."} /> : null}
          {runs && runs.length === 0 ? (
            <p className="text-sm text-muted-foreground">{zh ? "暂无组织任务，提交上方目标即可体验 1 对多拆解。" : "No org runs yet. Submit a goal above to trigger 1-to-Many dispatch."}</p>
          ) : null}
          {(runs ?? []).map((run) => (
            <article key={run.id} className="sheet space-y-3 p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="font-serif text-lg">{run.goal}</p>
                <span className="rounded-full bg-secondary px-2.5 py-0.5 font-mono text-xs">
                  {run.dagPlan?.containedByMemory ? "memory-hit" : run.status}
                </span>
              </div>
              {run.dagPlan?.subtasks && run.dagPlan.subtasks.length > 0 ? (
                <div className="flex flex-wrap gap-2">
                  {run.dagPlan.subtasks.map((st) => (
                    <span key={st.idempotencyKey} className="rounded border border-[#d9d0c0] bg-paper px-2 py-0.5 font-mono text-xs">
                      {st.preferredNodeType || "any"} · {st.skill}
                    </span>
                  ))}
                </div>
              ) : null}
              {run.finalOutput ? (
                <pre className="whitespace-pre-wrap rounded bg-paper p-3 font-mono text-xs leading-6">{run.finalOutput}</pre>
              ) : (
                <button
                  type="button"
                  disabled={advancingId === run.id}
                  onClick={() => handleAdvance(run.id)}
                  className={cn(buttonVariants({ size: "sm", variant: "outline" }), "bg-paper")}
                >
                  {advancingId === run.id ? (zh ? "推进中..." : "Advancing...") : zh ? "检查 SLA / 聚合结果" : "Check SLA & Aggregate"}
                </button>
              )}
            </article>
          ))}
        </div>

        <div className="space-y-8">
          <div className="space-y-3">
            <h2 className="font-serif text-2xl">{zh ? "群体画像 (BS + CS 节点)" : "Hybrid Roster (BS + CS)"}</h2>
            {!roster ? <LoadingLine text={zh ? "加载节点..." : "Loading roster..."} /> : null}
            {(roster ?? []).map((node) => {
              const isCs = node.nodeType === "agent_cs"
              const weights = node.capabilityWeights ? Object.entries(node.capabilityWeights) : []
              return (
                <div key={node.id} className="sheet space-y-2 p-4">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className={cn("size-2 rounded-full", node.available ? "bg-moss" : "bg-[#c7bfb0]")} />
                      <span className="font-serif text-lg">{node.name}</span>
                    </div>
                    <span className="rounded-full border border-[#d9d0c0] px-2 py-0.5 font-mono text-[11px]">
                      {isCs ? "CS Agent" : "BS Human"}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground">{node.bio}</p>
                  <div className="flex flex-wrap gap-1.5">
                    {node.skills.map((s) => (
                      <span key={s.name} className="rounded bg-secondary px-2 py-0.5 font-mono text-[11px]">
                        {s.name}
                      </span>
                    ))}
                  </div>
                  {weights.length > 0 ? (
                    <div className="pt-1 font-mono text-[11px] text-muted-foreground">
                      {weights.map(([skill, w]) => `${skill}: ${Math.round(w * 100)}%`).join(" · ")}
                    </div>
                  ) : null}
                </div>
              )
            })}
          </div>

          <div className="space-y-3">
            <h2 className="font-serif text-2xl">{zh ? "组织共同记忆" : "Shared Org Memory"}</h2>
            {!memories ? <LoadingLine text={zh ? "加载记忆库..." : "Loading memories..."} /> : null}
            {memories && memories.length === 0 ? (
              <p className="text-sm text-muted-foreground">{zh ? "完成高分协同任务后将自动蒸馏沉淀到此处。" : "Distilled consensus from high-scoring runs appears here."}</p>
            ) : null}
            {(memories ?? []).map((mem) => (
              <div key={mem.id} className="sheet space-y-2 p-4">
                <div className="flex items-center justify-between font-mono text-[11px] text-muted-foreground">
                  <span>{mem.scope}</span>
                  <span>
                    {mem.provenance?.avgScore ? `score ${mem.provenance.avgScore}` : "consensus"}
                  </span>
                </div>
                <p className="whitespace-pre-wrap text-xs leading-6">{mem.content}</p>
              </div>
            ))}
          </div>
        </div>
      </section>
    </div>
  )
}
