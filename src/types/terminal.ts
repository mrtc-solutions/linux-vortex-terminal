export type ThemeMode = 'matrix' | 'amber' | 'cyan' | 'crimson' | 'violet';

export interface LocalModel {
  id: string;
  name: string;
  tag: string;
  parameters: string;
  quantization: string;
  role: 'reasoning' | 'translator' | 'auditor';
  vramUsageMB: number;
  latencyMs: number;
  tokensPerSec: number;
  status: 'online' | 'inferring' | 'idle';
  color: string;
}

export interface FuzzyMembership {
  label: string;
  range: [number, number, number]; // [a, b, c] for triangular
  value: number; // membership degree 0-1
}

export interface FuzzyVariable {
  name: string;
  score: number; // raw input 0-100
  memberships: FuzzyMembership[];
}

export interface FuzzyRule {
  id: string;
  rule: string;
  weight: number;
  fired: boolean;
}

export interface FuzzyConsensusResult {
  confidenceVar: FuzzyVariable;
  precisionVar: FuzzyVariable;
  safetyVar: FuzzyVariable;
  rules: FuzzyRule[];
  centroid: number; // Defuzzified score 0 - 100
  recommendation: 'EXECUTE_OPTIMAL' | 'EXECUTE_SANDBOXED' | 'SAFETY_INTERLOCK_REQUIRED' | 'REJECT';
  explanation: string;
  deliberations: {
    modelId: string;
    modelName: string;
    thought: string;
    rawOutput: string;
    confidence: number;
  }[];
}

export interface AgentReachCapability {
  name: string;
  level: 'RESTRICTED' | 'SANDBOX_JAIL' | 'USERLAND' | 'RAW_SOCKETS' | 'ROOT_CAP_SYS_ADMIN';
  active: boolean;
  blastRadius: 'NEGLIGIBLE' | 'LOW' | 'MEDIUM' | 'HIGH';
}

export interface VerificationEvidenceItem {
  evidence_id: string;
  source_type: string;
  source_reference: string;
  content: string;
  timestamp: string;
  scope: string;
  content_hash: string;
  trust_level: string;
  truncated: boolean;
  omitted_chars: number;
  omitted_note: string;
  injection_suspected: boolean;
  included_in_model_prompt: boolean;
  execution_metadata?: Record<string, unknown>;
}

export interface VerificationClaim {
  claim_id: string;
  statement: string;
  category: string;
  originating_model: string;
  role: string;
  supporting_evidence_ids: string[];
  contradicting_evidence_ids: string[];
  verification_method: string;
  verification_result: string;
  remaining_uncertainty: string;
  invalid_citation_ids?: string[];
  deterministic_check_ids?: string[];
}

export interface VerificationRecord {
  record_id: string;
  objective: string;
  profile: string;
  created_at: string;
  evidence: {
    objective: string;
    fingerprint: string;
    item_count: number;
    included_count: number;
    items: VerificationEvidenceItem[];
    omitted: Record<string, unknown>[];
    injection_flags: Record<string, unknown>[];
  };
  models_consulted: {
    model: string;
    provider: string;
    role: string;
    state: string;
    latency_ms: number;
    evidence_fingerprint: string;
    evidence_ids_received: string[];
    unload_requested: boolean;
    unload_state: string;
    error: string;
    response_text: string;
    claim_count: number;
  }[];
  deterministic_checks: {
    check_id: string;
    method: string;
    target: string;
    outcome: string;
    expected: string;
    observed: string;
    details: string;
    supporting_evidence_ids: string[];
    contradicting_evidence_ids: string[];
  }[];
  claims: VerificationClaim[];
  triangulation: {
    outcome: string;
    evidence_support: string;
    resolved_disagreements: Record<string, unknown>[];
    unresolved_disagreements: Record<string, unknown>[];
    contradictions: Record<string, unknown>[];
    claim_verdicts: Record<string, unknown>[];
    missing_evidence: string[];
    reasoning: string;
    model_agreement: string;
  } | null;
  synthesis: {
    answer: string;
    evidence_support: string;
    verification_status: string;
    used_claim_ids: string[];
    evidence_ids_cited: string[];
    recommendations: string[];
    assumptions: string[];
    evidence_gaps: string[];
    limitations: string[];
  } | null;
  model_roster: Record<string, unknown>[];
  resource_mode: string;
  latency_ms: number;
  peak_memory_kb: number | null;
  authority_boundary: string;
}

export interface TerminalLine {
  id: string;
  timestamp: string;
  type: 'input' | 'output' | 'ai_orchestration' | 'error' | 'warning' | 'success' | 'system' | 'table';
  content: string;
  rawCommand?: string;
  translatedCommand?: string;
  orchestration?: FuzzyConsensusResult;
  verification?: VerificationRecord;
  tableData?: { headers: string[]; rows: (string | number)[][] };
  meta?: {
    modelName?: string;
    executionTimeMs?: number;
    exitCode?: number;
    reachLevel?: string;
    fileArtifactCreated?: string;
  };
}

export interface OutFileArtifact {
  id: string;
  path: string;
  filename: string;
  category: 'reports' | 'scans' | 'captures' | 'creds' | 'payloads' | 'logs';
  size: number; // in bytes
  createdAt: string;
  content: string;
  description: string;
  tags: string[];
}

export interface NetworkNode {
  id: string;
  ip: string;
  hostname: string;
  subnet: string;
  type: 'gateway' | 'target_server' | 'database' | 'pivot_host' | 'workstation' | 'firewall';
  status: 'scanned' | 'vulnerable' | 'compromised' | 'unreachable';
  os: string;
  ports: number[];
  services: { port: number; name: string; version: string; cve?: string }[];
  x: number;
  y: number;
  isPivoted?: boolean;
}

export interface NetworkLink {
  source: string;
  target: string;
  type: 'ethernet' | 'tunnel' | 'firewalled' | 'exploited';
  latency: number;
  activePackets?: boolean;
}

export interface VulnerabilityFinding {
  id: string;
  title: string;
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'INFO';
  cvss: number;
  target: string;
  port?: number;
  cve?: string;
  description: string;
  remediation: string;
  discoveredVia: string;
}

export interface PentestReport {
  id: string;
  title: string;
  targetScope: string;
  generatedAt: string;
  auditor: string;
  orchestrationEngines: string[];
  executiveSummary: string;
  riskScore: number;
  findings: VulnerabilityFinding[];
  commandsExecuted: string[];
  artifactsGenerated: string[];
}
