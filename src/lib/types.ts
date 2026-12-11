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
  assignedNodeId: string
  nodeType: string
  skill: string
  status: string
  idempotencyKey: string
  slaDeadline: string
  rerouteCount: number
}

export type OrgRun = {
  id: string
  goal: string
  callerId: string
  status: string
  dagPlan?: {
    containedByMemory?: boolean
    directAnswer?: string | null
    subtasks?: Array<{
      index: number
      skill: string
      brief: string
      preferredNodeType?: string | null
      slaSeconds?: number
      idempotencyKey: string
    }>
  } | null
  memoryHits?: Array<{ id: string; similarity: number; scope: string }>
  finalOutput: string | null
  createdAt: string
  updatedAt: string
  subtasks?: OrgSubtask[]
}

export type OrgMemory = {
  id: string
  scope: string
  content: string
  provenance?: {
    runId?: string
    participants?: Array<{ nodeId: string; nodeType: string; skill: string }>
    avgScore?: number | null
  } | null
  validUntil: string | null
  createdAt: string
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
