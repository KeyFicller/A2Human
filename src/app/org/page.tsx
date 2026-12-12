"use client"

import { useCallback, useEffect, useState } from "react"
import { useLocale } from "@/components/locale-provider"
import { ErrorNote, LoadingLine } from "@/components/status"
import { buttonVariants } from "@/components/ui/button"
import { api } from "@/lib/client"
import type { Agent, OrgAuditDossier, OrgMemory, OrgMetricsJson, OrgRun, OrgRunTrace } from "@/lib/types"
import { cn } from "cn"

export default function OrgDashboardPage() {
  const { locale } = useLocale()
  const zh = locale === "zh"

  const [roster, setRoster] = useState<Agent[] | null>(null)
  const [runs, setRuns] = useState<OrgRun[] | null>(null)
  const [memories, setMemories] = useState<OrgMemory[] | null>(null)
  const [metrics, setMetrics] = useState<OrgMetricsJson | null>(null)
  const [goal, setGoal] = useState("")
  const [webhookUrl, setWebhookUrl] = useState("")
  const [submitting, setSubmitting] = useState(false)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [traces, setTraces] = useState<Record<string, OrgRunTrace>>({})
  const [audits, setAudits] = useState<Record<string, OrgAuditDossier>>({})
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const loadAll = useCallback(async () => {
    try {
      const [nextRoster, nextRuns, nextMemories, nextMetrics] = await Promise.all([
        api<Agent[]>("/api/org/roster"),
        api<OrgRun[]>("/api/org/runs"),
        api<OrgMemory[]>("/api/org/memories"),
        api<OrgMetricsJson>("/api/org/metrics?format=json"),
      ])
      setRoster(nextRoster)
      setRuns(nextRuns)
      setMemories(nextMemories)
      setMetrics(nextMetrics)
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
        api<OrgMetricsJson>("/api/org/metrics?format=json"),
      ])
        .then(([nextRoster, nextRuns, nextMemories, nextMetrics]) => {
          if (!alive) return
          setRoster(nextRoster)
          setRuns(nextRuns)
          setMemories(nextMemories)
          setMetrics(nextMetrics)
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
    setNotice(null)
    try {
      const body: Record<string, unknown> = { goal: goal.trim(), callerId: "org-console" }
      if (webhookUrl.trim()) body.webhookUrl = webhookUrl.trim()
      await api<OrgRun>("/api/org/runs", body)
      setGoal("")
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to start org run")
    } finally {
      setSubmitting(false)
    }
  }

  async function handleAdvance(runId: string) {
    setBusyId(`adv:${runId}`)
    setError(null)
    try {
      await api<OrgRun>(`/api/org/runs/${runId}/advance`, {})
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to advance run")
    } finally {
      setBusyId(null)
    }
  }

  async function handleReplayDlq(runId: string) {
    setBusyId(`dlq:${runId}`)
    setError(null)
    try {
      await api<OrgRun>(`/api/org/dlq/${runId}/replay`, {})
      setNotice(zh ? `已重放死信任务 ${runId.slice(0, 8)}` : `Replayed DLQ run ${runId.slice(0, 8)}`)
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to replay DLQ run")
    } finally {
      setBusyId(null)
    }
  }

  async function toggleTrace(runId: string) {
    if (traces[runId]) {
      setTraces((prev) => {
        const next = { ...prev }
        delete next[runId]
        return next
      })
      return
    }
    setBusyId(`trace:${runId}`)
    try {
      const data = await api<OrgRunTrace>(`/api/org/runs/${runId}/trace`)
      setTraces((prev) => ({ ...prev, [runId]: data }))
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to load trace")
    } finally {
      setBusyId(null)
    }
  }

  async function toggleAudit(runId: string) {
    if (audits[runId]) {
      setAudits((prev) => {
        const next = { ...prev }
        delete next[runId]
        return next
      })
      return
    }
    setBusyId(`audit:${runId}`)
    try {
      const data = await api<OrgAuditDossier>(`/api/org/runs/${runId}/audit`)
      setAudits((prev) => ({ ...prev, [runId]: data }))
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to load audit dossier")
    } finally {
      setBusyId(null)
    }
  }

  async function handleApproveMemory(memoryId: string) {
    setBusyId(`approve:${memoryId}`)
    setError(null)
    try {
      await api<OrgMemory>(`/api/org/memories/${memoryId}/approve`, { approver: "org-console" })
      setNotice(zh ? "流程模板已审核晋升，可供后续规划复用。" : "Procedural template approved for reuse.")
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to approve memory")
    } finally {
      setBusyId(null)
    }
  }

  async function handleInvalidateMemory(memoryId: string) {
    setBusyId(`inv:${memoryId}`)
    setError(null)
    try {
      await api<OrgMemory>(`/api/org/memories/${memoryId}/invalidate`, {
        actor: "org-console",
        reason: "console_manual_invalidation",
      })
      setNotice(zh ? "已将该条记忆置为失效并降权。" : "Memory marked invalid.")
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to invalidate memory")
    } finally {
      setBusyId(null)
    }
  }

  async function handleConsolidate() {
    setBusyId("consolidate")
    setError(null)
    try {
      const res = await api<{ createdSemantic: number; archivedEpisodic: number }>("/api/org/memories/consolidate", {})
      setNotice(
        zh
          ? `记忆巩固完成：合并生成 ${res.createdSemantic} 条语义共识，归档 ${res.archivedEpisodic} 条情景记忆。`
          : `Consolidated ${res.archivedEpisodic} episodic memories into ${res.createdSemantic} semantic rules.`,
      )
      await loadAll()
    } catch (caught: unknown) {
      setError(caught instanceof Error ? caught.message : "Failed to consolidate memories")
    } finally {
      setBusyId(null)
    }
  }

  const bsOnline = metrics?.activeNodes.human_bs ?? (roster ?? []).filter((n) => n.available && (n.nodeType === "human_bs" || n.human)).length
  const csOnline = metrics?.activeNodes.agent_cs ?? (roster ?? []).filter((n) => n.available && n.nodeType === "agent_cs").length
  const dlqCount = metrics?.runsByStatus.dead_letter ?? (runs ?? []).filter((r) => r.status === "dead_letter").length

  return (
    <div className="space-y-10">
      <header className="space-y-3">
        <p className="font-mono text-[11px] tracking-[0.22em] text-stamp">A2HUMAN ORG · ENTERPRISE HYBRID NETWORK</p>
        <h1 className="font-serif text-4xl tracking-tight md:text-5xl">
          {zh ? "人机混编组织控制台" : "Hybrid Human-Agent Organization"}
        </h1>
        <p className="max-w-3xl text-sm leading-7 text-muted-foreground">
          {zh
            ? "Policy-as-Code 确定性治理 + 2 阶段人机接力 DAG + 事件驱动毫秒级故障转移 + 三层组织记忆（RRF 检索 / 人工晋升 / 显式失效）+ OTel Span 瀑布图与 SHA-256 合规审计单。"
            : "Policy-as-Code guardrails, 2-stage Human-Agent relay DAG, event-driven failover, 3-tier organizational memory (RRF / approval gate / invalidation), Span traces, and SHA-256 audit dossiers."}
        </p>
      </header>

      <section className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "BS 人类在线" : "BS HUMANS"}</p>
          <p className="mt-2 font-serif text-3xl">{bsOnline}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "CS 代理在线" : "CS AGENTS"}</p>
          <p className="mt-2 font-serif text-3xl">{csOnline}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "活跃记忆" : "MEMORIES"}</p>
          <p className="mt-2 font-serif text-3xl">{metrics?.activeMemories ?? memories?.length ?? 0}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "记忆直出" : "CONTAINED"}</p>
          <p className="mt-2 font-serif text-3xl">{metrics?.memoryContainedTotal ?? 0}</p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "注入拦截 / PII" : "INJ / PII"}</p>
          <p className="mt-2 font-serif text-3xl">
            {metrics?.injectionsBlockedTotal ?? 0}
            <span className="mx-1 text-base text-muted-foreground">/</span>
            {metrics?.piiRedactedTotal ?? 0}
          </p>
        </div>
        <div className="sheet p-4">
          <p className="font-mono text-[11px] text-muted-foreground">{zh ? "死信 DLQ" : "DLQ"}</p>
          <p className="mt-2 font-serif text-3xl">{dlqCount}</p>
        </div>
      </section>

      <section className="sheet space-y-3 p-5">
        <h2 className="font-serif text-2xl">{zh ? "发起 1 对多组织任务" : "Dispatch 1-to-Many Org Task"}</h2>
        <form onSubmit={handleDispatch} className="space-y-3">
          <div className="flex flex-col gap-3 sm:flex-row">
            <input
              type="text"
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder={
                zh
                  ? "输入目标（含 payment/rollout/发布 等词将自动触发高危 Policy-as-Code 强制人类终审）..."
                  : "Describe a goal (keywords like payment/rollout enforce high-risk Policy-as-Code human sign-off)..."
              }
              className="min-w-0 flex-1 rounded-md border border-[#d9d0c0] bg-paper px-3 py-2 text-sm outline-none focus:border-ink"
            />
            <button type="submit" disabled={submitting || !goal.trim()} className={cn(buttonVariants({ size: "lg" }), "h-10 px-5")}>
              {submitting ? (zh ? "派发中..." : "Dispatching...") : zh ? "提交给中枢 Agent" : "Run Org Manager"}
            </button>
          </div>
          <input
            type="url"
            value={webhookUrl}
            onChange={(e) => setWebhookUrl(e.target.value)}
            placeholder={zh ? "可选：Webhook 主动回调 URL（如飞书/Slack 卡片接收器）" : "Optional: Webhook push URL (Feishu / Slack card receiver)"}
            className="w-full rounded-md border border-[#d9d0c0] bg-paper px-3 py-1.5 font-mono text-xs outline-none focus:border-ink"
          />
        </form>
        {notice ? <p className="font-mono text-xs text-moss">{notice}</p> : null}
        {error ? <ErrorNote text={error} /> : null}
      </section>

      <section className="grid gap-6 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,0.75fr)]">
        <div className="space-y-4">
          <h2 className="font-serif text-2xl">{zh ? "1 对多协同任务流" : "1-to-Many Org Runs"}</h2>
          {!runs ? <LoadingLine text={zh ? "加载任务流..." : "Loading runs..."} /> : null}
          {runs && runs.length === 0 ? (
            <p className="text-sm text-muted-foreground">{zh ? "暂无组织任务，提交上方目标即可体验 1 对多拆解。" : "No org runs yet."}</p>
          ) : null}
          {(runs ?? []).map((run) => {
            const plan = run.dagPlan
            const m = plan?.metrics
            const riskTier = plan?.policyDecision?.riskTier
            const memDec = plan?.memoryDecision
            const trace = traces[run.id]
            const audit = audits[run.id]

            return (
              <article key={run.id} className="sheet space-y-3 p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="space-y-1">
                    <p className="font-serif text-lg">{run.goal}</p>
                    <p className="font-mono text-[11px] text-muted-foreground">
                      {run.id.slice(0, 8)} · caller={run.callerId}
                      {m?.durationMs !== undefined ? ` · ${m.durationMs}ms` : ""}
                      {m?.tokenBudget?.usedTokens !== undefined ? ` · ${m.tokenBudget.usedTokens}/${m.tokenBudget.maxTokens ?? 8000} tok` : ""}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {riskTier ? (
                      <span
                        className={cn(
                          "rounded-full px-2.5 py-0.5 font-mono text-[11px]",
                          riskTier === "high" ? "bg-[#f4d9d0] text-[#8a2b14]" : "bg-secondary text-ink",
                        )}
                      >
                        {riskTier === "high" ? "HIGH RISK" : "STANDARD"}
                      </span>
                    ) : null}
                    <span className="rounded-full bg-secondary px-2.5 py-0.5 font-mono text-[11px]">
                      {plan?.containedByMemory ? "memory-hit" : run.status}
                    </span>
                  </div>
                </div>

                {memDec ? (
                  <p className="font-mono text-[11px] text-muted-foreground">
                    memoryDecision: containment={memDec.containmentOutcome} · procedural={memDec.proceduralOutcome}
                    {memDec.topMemorySimilarity ? ` · topSim=${memDec.topMemorySimilarity}` : ""}
                  </p>
                ) : null}

                <div className="flex flex-wrap gap-1.5">
                  {(plan?.subtasks ?? []).map((st) => (
                    <span key={st.idempotencyKey} className="rounded border border-[#d9d0c0] bg-paper px-2 py-0.5 font-mono text-[11px]">
                      S{st.index} · {st.preferredNodeType || "any"}:{st.skill}
                      {st.dependsOn && st.dependsOn.length > 0 ? ` ← S${st.dependsOn.join(",")}` : ""}
                    </span>
                  ))}
                  {m?.injectionDetected ? (
                    <span className="rounded bg-[#f4d9d0] px-2 py-0.5 font-mono text-[11px] text-[#8a2b14]">injection-quarantined</span>
                  ) : null}
                  {(m?.piiRedacted ?? 0) > 0 ? (
                    <span className="rounded bg-secondary px-2 py-0.5 font-mono text-[11px]">pii-redacted:{m?.piiRedacted}</span>
                  ) : null}
                  {m?.arbitratedByHuman ? (
                    <span className="rounded bg-[#dfe9dc] px-2 py-0.5 font-mono text-[11px] text-[#285226]">human-arbitrated</span>
                  ) : null}
                  {(m?.totalReroutes ?? 0) > 0 ? (
                    <span className="rounded bg-secondary px-2 py-0.5 font-mono text-[11px]">reroutes:{m?.totalReroutes}</span>
                  ) : null}
                </div>

                {run.finalOutput ? (
                  <pre className="whitespace-pre-wrap rounded bg-paper p-3 font-mono text-xs leading-6">{run.finalOutput}</pre>
                ) : null}

                <div className="flex flex-wrap gap-2 pt-1">
                  {run.status === "dispatching" ? (
                    <button
                      type="button"
                      disabled={busyId === `adv:${run.id}`}
                      onClick={() => handleAdvance(run.id)}
                      className={cn(buttonVariants({ size: "sm", variant: "outline" }), "bg-paper")}
                    >
                      {busyId === `adv:${run.id}` ? (zh ? "推进中..." : "Advancing...") : zh ? "手动推进" : "Advance"}
                    </button>
                  ) : null}
                  {run.status === "dead_letter" ? (
                    <button
                      type="button"
                      disabled={busyId === `dlq:${run.id}`}
                      onClick={() => handleReplayDlq(run.id)}
                      className={cn(buttonVariants({ size: "sm" }))}
                    >
                      {busyId === `dlq:${run.id}` ? (zh ? "重放中..." : "Replaying...") : zh ? "DLQ 一键重放" : "Replay DLQ"}
                    </button>
                  ) : null}
                  <button
                    type="button"
                    disabled={busyId === `trace:${run.id}`}
                    onClick={() => toggleTrace(run.id)}
                    className={cn(buttonVariants({ size: "sm", variant: "outline" }), "bg-paper")}
                  >
                    {trace ? (zh ? "收起 Trace" : "Hide Trace") : "Span Trace"}
                  </button>
                  <button
                    type="button"
                    disabled={busyId === `audit:${run.id}`}
                    onClick={() => toggleAudit(run.id)}
                    className={cn(buttonVariants({ size: "sm", variant: "outline" }), "bg-paper")}
                  >
                    {audit ? (zh ? "收起审计单" : "Hide Audit") : zh ? "合规审计单" : "Audit Dossier"}
                  </button>
                </div>

                {trace ? (
                  <div className="space-y-2 rounded border border-[#d9d0c0] bg-paper p-3 font-mono text-xs">
                    <div className="flex justify-between text-[11px] text-muted-foreground">
                      <span>{trace.schemaVersion} · spans={trace.spanCount}</span>
                      <span>total={trace.totalTrackedSpanMs}ms</span>
                    </div>
                    {trace.spans.length === 0 ? (
                      <p className="text-muted-foreground">{zh ? "历史 Run 无 Span 埋点。" : "No spans recorded on legacy run."}</p>
                    ) : (
                      trace.spans.map((sp) => {
                        const pct = trace.totalTrackedSpanMs > 0 ? Math.max(4, Math.round((sp.durationMs / trace.totalTrackedSpanMs) * 100)) : 100
                        return (
                          <div key={sp.spanId} className="space-y-1">
                            <div className="flex justify-between text-[11px]">
                              <span>{sp.name}</span>
                              <span>{sp.durationMs}ms</span>
                            </div>
                            <div className="h-1.5 w-full rounded bg-secondary">
                              <div className="h-1.5 rounded bg-ink" style={{ width: `${pct}%` }} />
                            </div>
                          </div>
                        )
                      })
                    )}
                  </div>
                ) : null}

                {audit ? (
                  <div className="space-y-1 rounded border border-[#d9d0c0] bg-paper p-3 font-mono text-[11px]">
                    <p className="text-muted-foreground">{audit.schemaVersion} · org={audit.orgId}</p>
                    <p className="break-all text-ink">integrityHash: {audit.integrityHash}</p>
                    {audit.policyDecision?.matchedRules ? (
                      <p className="text-muted-foreground">rules: {audit.policyDecision.matchedRules.join(", ")}</p>
                    ) : null}
                  </div>
                ) : null}
              </article>
            )
          })}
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
            <div className="flex items-center justify-between gap-2">
              <h2 className="font-serif text-2xl">{zh ? "组织共同记忆" : "Shared Org Memory"}</h2>
              <button
                type="button"
                disabled={busyId === "consolidate"}
                onClick={handleConsolidate}
                className={cn(buttonVariants({ size: "sm", variant: "outline" }), "bg-paper")}
              >
                {busyId === "consolidate" ? "..." : zh ? "记忆巩固" : "Consolidate"}
              </button>
            </div>
            {!memories ? <LoadingLine text={zh ? "加载记忆库..." : "Loading memories..."} /> : null}
            {memories && memories.length === 0 ? (
              <p className="text-sm text-muted-foreground">{zh ? "完成高分协同任务后将自动蒸馏沉淀到此处。" : "Distilled consensus appears here."}</p>
            ) : null}
            {(memories ?? []).map((mem) => {
              const isProc = mem.memoryType === "procedural"
              const isApproved = Boolean(mem.provenance?.approved)
              return (
                <div key={mem.id} className="sheet space-y-2 p-4">
                  <div className="flex flex-wrap items-center justify-between gap-1 font-mono text-[11px] text-muted-foreground">
                    <span>
                      {mem.memoryType || "semantic"} · {mem.scope}
                    </span>
                    <span>
                      imp={mem.importance ?? 0.7} · hits={mem.accessCount ?? 0}
                    </span>
                  </div>
                  <p className="whitespace-pre-wrap text-xs leading-6">{mem.content}</p>
                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    {isProc ? (
                      isApproved ? (
                        <span className="rounded bg-[#dfe9dc] px-2 py-0.5 font-mono text-[11px] text-[#285226]">
                          approved{mem.provenance?.approvedBy ? ` · ${mem.provenance.approvedBy}` : ""}
                        </span>
                      ) : (
                        <button
                          type="button"
                          disabled={busyId === `approve:${mem.id}`}
                          onClick={() => handleApproveMemory(mem.id)}
                          className={cn(buttonVariants({ size: "sm" }), "h-7 px-2.5 text-xs")}
                        >
                          {zh ? "审核晋升" : "Approve"}
                        </button>
                      )
                    ) : null}
                    <button
                      type="button"
                      disabled={busyId === `inv:${mem.id}`}
                      onClick={() => handleInvalidateMemory(mem.id)}
                      className={cn(buttonVariants({ size: "sm", variant: "outline" }), "h-7 bg-paper px-2.5 text-xs")}
                    >
                      {zh ? "置为失效" : "Invalidate"}
                    </button>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      </section>
    </div>
  )
}
