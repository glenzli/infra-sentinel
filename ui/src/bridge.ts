import { invoke } from "@tauri-apps/api/core";

export interface DesktopStartupStatus {
  supported: boolean;
  enabled: boolean;
}

export function getDesktopStartup(): Promise<DesktopStartupStatus> {
  return invoke<DesktopStartupStatus>("desktop_startup_get");
}

export function setDesktopStartup(enabled: boolean): Promise<DesktopStartupStatus> {
  return invoke<DesktopStartupStatus>("desktop_startup_set", { enabled });
}

export type OverallStatus = "healthy" | "warning" | "critical" | "degraded" | string;

export interface SourceProjection {
  id: string;
  kind: string;
  resource_id: string;
  label: string;
  enabled: boolean;
  status: string;
  updated_at?: string;
}

export interface ResourceProjection {
  id: string;
  category: string;
  status: OverallStatus;
  enabled: boolean;
  primary_metric: string;
  primary_value: number;
  primary_unit: string;
  primary_source_id: string;
  source_count: number;
  online_source_count: number;
}

export interface CollectorProjection {
  capability: {
    id: string;
    source_id: string;
    source_kind: string;
    resource_id: string;
    metrics: string[];
  };
  status: string;
  point_count: number;
  error_kind?: string;
}

export interface NetworkDiagnosticsProjection {
  local_controller?: {
    status: string;
    reason?: "controller_missing" | "platform_unsupported" | "sample_failed" | null;
    last_observed_at?: string | null;
  };
  traffic_alert?: {
    level?: string;
    windows?: Record<string, Record<string, number>>;
    window_seconds?: Record<string, number>;
    threshold_bytes?: Record<string, number>;
  };
  daily_usage_guards?: Array<Record<string, unknown>>;
}

export type DiagnosticCategory = "source" | "network" | "system" | "facility" | "upstream";
export type DiagnosticSeverity = "info" | "warning" | "critical";
export type DiagnosticTransition = "raised" | "changed" | "recovered";
export type DiagnosticObservationStatus = "observed" | "unknown" | "disabled" | "unobserved";

export interface ActiveDiagnostic {
  id: string;
  category: DiagnosticCategory;
  source_id: string;
  source_label: string;
  code: string;
  severity: DiagnosticSeverity;
  observed_at: string;
  started_at: string;
  title: string;
  title_zh: string;
  detail: string;
  detail_zh: string;
  observation_status: DiagnosticObservationStatus;
}

export interface DiagnosticEvent extends ActiveDiagnostic {
  diagnostic_id: string;
  transition: DiagnosticTransition;
  repeat?: {
    transition_count: number;
    occurrence_count: number;
    first_observed_at: string;
    last_recovered_at: string | null;
  };
}

export interface DiagnosticCoverage {
  id: string;
  category: DiagnosticCategory;
  source_id: string;
  source_label: string;
  code: string;
  observation_status: DiagnosticObservationStatus;
  observed_at: string | null;
  freshness: "current" | "stale" | "unknown";
}

export interface DiagnosticsProjection {
  schema: string;
  available: boolean;
  generated_at: string;
  observed_at: string | null;
  history_started_at: string | null;
  retention_days: number;
  unobserved_pending_seconds?: number;
  active_count: number;
  active: ActiveDiagnostic[];
  long_unobserved?: ActiveDiagnostic[];
  events: DiagnosticEvent[];
  truncated: boolean;
  coverage: DiagnosticCoverage[];
  freshness: "current" | "stale" | "unknown";
  history_truncated?: boolean;
  sample_truncated?: boolean;
  error_code?: string;
}

export interface FacilityMetric {
  id: string;
  kind: "gauge" | "counter" | "state" | string;
  value: number | string | boolean;
  unit?: string;
  window_seconds?: number;
  dimensions?: Record<string, string>;
}

export interface FacilityObservationSnapshot {
  schema: string;
  schema_version: string;
  captured_at: string;
  sequence: number;
  status: { state: string; reason_codes: string[] };
  headline_metrics: string[];
  metrics: FacilityMetric[];
  issues: Array<{ code: string; severity: string; subject_id?: string; observed_at: string }>;
  extensions?: Record<string, unknown>;
}

export interface FacilityProjection {
  id: string;
  kind: string;
  instance_id: string;
  generation: string;
  label: string;
  status: string;
  observed_at?: string;
  console_url?: string;
  protocol: string;
  protocol_version: string;
  binding: string;
  snapshot?: FacilityObservationSnapshot;
  error_kind?: string;
}

export interface FacilitiesProjection {
  schema: string;
  status: string;
  total: number;
  healthy: number;
  attention: number;
  items: FacilityProjection[];
  error_kind?: string;
}

export interface UpstreamComponentProjection {
  id: string;
  name: string;
  status: string;
  level: string;
  group?: string;
}

export interface UpstreamIncidentProjection {
  id: string;
  name: string;
  status: string;
  impact: string;
  level: string;
  updated_at?: string;
  url?: string;
}

export interface UpstreamProviderProjection {
  id: string;
  label: string;
  status: string;
  available: boolean;
  description: string;
  observed_at: string;
  official_updated_at?: string;
  status_url: string;
  components: UpstreamComponentProjection[];
  incidents: UpstreamIncidentProjection[];
  error_kind?: string;
}

export interface UpstreamStatusProjection {
  schema: string;
  status: string;
  total: number;
  healthy: number;
  attention: number;
  unknown: number;
  updated_at: string;
  items: UpstreamProviderProjection[];
}

export interface InfraProjection {
  overall: { status: OverallStatus; active_alerts: number };
  resources: ResourceProjection[];
  sources: SourceProjection[];
  collectors?: CollectorProjection[];
  network_diagnostics?: NetworkDiagnosticsProjection;
  diagnostics?: DiagnosticsProjection;
  ai_usage?: Record<string, unknown>;
  facilities?: FacilitiesProjection;
  upstream_status?: UpstreamStatusProjection;
  system?: SystemResourceProjection;
}

export interface SystemResourceProjection {
  schema: string;
  available: boolean;
  platform: string;
  capabilities: string[];
  status: OverallStatus;
  quality: string;
  reasons: string[];
  observed_at: string;
  cpu: { percent: number };
  memory: {
    pressure: string;
    pressure_exact: boolean;
    total_bytes: number;
    available_bytes: number;
    compressed_bytes: number;
    swap_used_bytes: number;
    swapin_bytes_per_second: number;
    swapout_bytes_per_second: number;
  };
  disk: {
    total_bytes: number;
    free_bytes: number;
    used_percent: number;
    read_bytes_per_second: number;
    write_bytes_per_second: number;
    read_iops: number;
    write_iops: number;
    physical_io_available: boolean;
    attribution?: {
      available: boolean;
      ready: boolean;
      coverage_ratio: number | null;
      attributed_read_bytes_per_second: number;
      attributed_write_bytes_per_second: number;
      unattributed_read_bytes_per_second: number;
      unattributed_write_bytes_per_second: number;
      observed_processes: number;
      skipped_processes: number;
      error_kind?: string;
      apps: Array<{
        id: string;
        label: string;
        read_bytes_per_second: number;
        write_bytes_per_second: number;
        process_count: number;
      }>;
    };
    health?: {
      state: string;
      observed_at: string;
      reason_codes: string[];
      read_errors: number | null;
      write_errors: number | null;
      read_retries: number | null;
      write_retries: number | null;
      interval_seconds: number;
    };
    smart?: {
      source: "smartctl";
      observed_at: string;
      interval_seconds: number;
      state: string;
      devices: Array<{
        index: number;
        state: string;
        temperature_celsius: number | null;
        percentage_used: number | null;
        available_spare_percent: number | null;
        lifetime_read_bytes: number | null;
        lifetime_write_bytes: number | null;
        power_on_hours: number | null;
        media_errors: number | null;
      }>;
    };
  };
  thermal: { state: string };
  persistence: { interval_seconds: number };
  privacy: string;
}

export interface AgentProjection {
  schema: string;
  updated_at: string;
  protocol: { schema: string; transport: string };
  infra: InfraProjection;
  session: Record<string, unknown>;
  vps: Record<string, unknown>;
  xray_stats: Record<string, unknown>;
}

export interface CommandReceipt {
  id: string;
}

export interface AgentCommandResult {
  schema: string;
  id: string;
  type: string;
  status: "ok" | "rejected" | "error";
  message?: string;
  payload?: Record<string, unknown>;
}

export function readProjection(): Promise<AgentProjection | null> {
  return invoke<AgentProjection | null>("read_projection");
}

export function resetSession(): Promise<CommandReceipt> {
  return submitAgentCommand("session.reset", {});
}

export function submitAgentCommand(commandType: string, payload: Record<string, unknown>): Promise<CommandReceipt> {
  return invoke<CommandReceipt>("submit_agent_command", { commandType, payload });
}

export function readAgentCommandResult(commandId: string): Promise<AgentCommandResult | null> {
  return invoke<AgentCommandResult | null>("read_agent_command_result", { commandId });
}

export function openConsole(url: string): Promise<void> {
  return invoke<void>("open_console", { url });
}

export function openExternalStatus(url: string): Promise<void> {
  return invoke<void>("open_external_status", { url });
}
