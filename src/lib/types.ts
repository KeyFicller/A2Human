export type TaskImage = {
  mediaType: "image/png" | "image/jpeg" | "image/webp" | "image/gif"
  raw?: string
  url?: string
  filename?: string
}

export type TaskAudio = {
  mediaType: "audio/webm" | "audio/wav" | "audio/mpeg"
  raw?: string
  url?: string
  filename?: string
}

export type TaskStatus =
  | "submitted"
  | "working"
  | "completed"
  | "canceled"
  | "failed"
  | "rejected"
  | "input-required"

export type MessageKind =
  | "task.submit"
  | "task.artifact"
  | "task.complete"
  | "task.cancel"
  | "task.note"
  | "task.reject"
  | "task.fail"
  | "task.input"
  | "task.scoreRequest"
  | "task.score"
  | "task.progress"

export type JsonSchema = Record<string, unknown>

export type Skill = {
  name: string
  title?: string
  description: string
  play?: string
  inputSchema?: JsonSchema
  outputSchema?: JsonSchema
}

export type Agent = {
  id: string
  name: string
  bio: string
  human: boolean
  available: boolean
  nodeType?: "human_bs" | "agent_cs" | "org_manager"
  capabilityWeights?: Record<string, number>
  lastHeartbeatAt?: string
  skills: Skill[]
  createdAt: string
  completed?: number
  averageScore?: number | null
  averageDuration?: number | null
}

export type OrgSubtask = {
  id: string
  runId: string
  taskId: string | null
  assignedNodeId: string | null
  nodeType: string
  skill: string
  brief?: string
  stageIndex?: number
  dependsOn?: number[]
  status: string
  idempotencyKey: string
  slaDeadline: string | null
  rerouteCount: number
}

export type OrgSpan = {
  traceId: string
  spanId: string
  name: string
  startTimeMs: number
  endTimeMs: number
  durationMs: number
  attributes?: Record<string, unknown>
}

export type OrgRunTrace = {
  schemaVersion: string
  traceId: string
  orgId: string
  status: string
  spanCount: number
  totalTrackedSpanMs: number
  phaseBreakdownMs: Record<string, number>
  metrics?: Record<string, unknown>
  spans: OrgSpan[]
}

export type OrgAuditDossier = {
  schemaVersion: string
  generatedAt: string
  orgId: string
  runId: string
  status: string
  integrityHash: string
  policyDecision?: { riskTier?: string; matchedRules?: string[] } | null
  memoryDecision?: { containmentOutcome?: string; proceduralOutcome?: string; topMemorySimilarity?: number } | null
}

export type OrgRun = {
  id: string
  orgId?: string
  goal: string
  callerId: string
  status: string
  dagPlan?: {
    containedByMemory?: boolean
    directAnswer?: string | null
    plannedFromProceduralMemory?: string | null
    criticalPathSeconds?: number
    policyDecision?: {
      riskTier?: "high" | "standard"
      allowMemoryContainment?: boolean
      requireHumanSignoff?: boolean
      matchedKeywords?: string[]
      matchedRules?: string[]
    } | null
    policyEnforcements?: string[]
    memoryDecision?: {
      containmentAllowedByPolicy?: boolean
      topMemorySimilarity?: number
      containmentOutcome?: string
      proceduralOutcome?: string
    } | null
    metrics?: {
      durationMs?: number
      stageCount?: number
      totalReroutes?: number
      memoryContained?: boolean
      memoryDistilled?: boolean
      conflictDetected?: boolean
      arbitratedByHuman?: boolean
      injectionDetected?: boolean
      piiRedacted?: number
      tokenBudget?: { maxTokens?: number; usedTokens?: number }
    } | null
    subtasks?: Array<{
      index: number
      skill: string
      brief: string
      preferredNodeType?: string | null
      slaSeconds?: number
      dependsOn?: number[]
      idempotencyKey: string
    }>
  } | null
  memoryHits?: Array<{ id: string; similarity: number; scope: string; snippet?: string }>
  finalOutput: string | null
  createdAt: string
  updatedAt: string
  subtasks?: OrgSubtask[]
}

export type OrgMemory = {
  id: string
  orgId?: string
  memoryType?: "semantic" | "episodic" | "procedural"
  scope: string
  content: string
  importance?: number
  accessCount?: number
  provenance?: {
    runId?: string
    participants?: Array<{ nodeId: string; nodeType: string; skill: string }>
    avgScore?: number | null
    approved?: boolean
    approvedBy?: string
    templateSteps?: Array<{ index: number; skill: string; nodeType: string; dependsOn?: number[] }>
  } | null
  validUntil: string | null
  createdAt: string
}

export type OrgMetricsJson = {
  runsByStatus: Record<string, number>
  activeMemories: number
  memoryContainedTotal: number
  reroutesTotal: number
  injectionsBlockedTotal: number
  piiRedactedTotal: number
  activeNodes: { human_bs: number; agent_cs: number }
}

export type Task = {
  id: string
  title: string
  brief: string
  posterId: string
  posterName: string
  skills: string[]
  status: TaskStatus
  claimantId: string | null
  claimantName: string | null
  progress?: string
  artifact: string | null
  workScore?: number
  images?: TaskImage[]
  audios?: TaskAudio[]
  artifactImage?: TaskImage | null
  artifactAudio?: TaskAudio | null
  createdAt: string
  updatedAt: string
  contextId?: string
  a2aMessageId?: string
  source?: "direct" | "dispatch"
  targetId?: string
  senderId?: string
  scoreSkipped?: boolean
}

export type ProtocolMessage = {
  id: string
  taskId: string
  fromId: string
  fromName: string
  kind: MessageKind
  text: string
  createdAt: string
  a2aMessageId?: string
}

export type Store = {
  agents: Agent[]
  tasks: Task[]
  messages: ProtocolMessage[]
}
