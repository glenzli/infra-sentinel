import "./ai_usage_view.css";
import { AgentProjection, ResourceProjection, SourceProjection } from "./bridge";
import { asArray, asRecord, formatTokens, number } from "./format";
import { currentLocale, tr } from "./i18n";
import { TimeBucketBarBucket, TimeBucketBarSeries, renderTimeBucketBarChart } from "./time_bucket_bar_chart";
import { renderDailyActivityCalendar } from "./daily_activity_calendar";
import { AiAnalysisSnapshot, AiHistoryVisual, AiModelMeasure, AiTimeRange, AiViewMode } from "./ai_analysis";
import { AnalysisTimeWindow, analysisTimeWindow } from "./analysis_time";
import { AttentionDiagnostic, renderAttentionDiagnostics } from "./attention_diagnostics";
import {
  ProjectedUsage, UsageInterval, aggregateByModel, aggregateBySource, canonicalModelId, completeDailyBuckets,
  completeIntervalEpochs, modelTotalsForSource, projectCodexCallers, projectUsage,
} from "./ai_usage_series";
import { PriceReference, projectPriceReference } from "./ai_price_reference";

const MODEL_COLORS = ["#3178dc", "#9168c6", "#329260", "#c7792d", "#278d94", "#7b8794"];
const SOURCE_COLORS = ["#3178dc", "#9168c6", "#329260", "#c7792d", "#278d94", "#7b8794"];

function escapeHtml(value: unknown): string {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#039;", '"': "&quot;" })[char] ?? char);
}

function modelLabel(identifier: string): string {
  if (identifier === "__unattributed__") return tr("Missing model metadata", "缺少模型信息");
  if (identifier === "__priced_unattributed__") return tr("Priced usage without model attribution", "已计价但未归属模型的用量");
  return identifier;
}

function localized(value: unknown): string {
  const text = asRecord(value);
  return String(text[currentLocale() === "zh" ? "zh" : "en"] ?? text.en ?? text.zh ?? "");
}

function formatMetric(value: unknown, unit: unknown = "tokens"): string {
  if (unit === "tokens/s" || unit === "seconds") {
    const amount = new Intl.NumberFormat(undefined, { maximumFractionDigits: unit === "seconds" ? 2 : 1 }).format(number(value));
    return `${amount} ${unit === "seconds" ? "s" : "tokens/s"}`;
  }
  if (unit === "count") return new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 }).format(number(value));
  if (unit === "usd") {
    const amount = number(value);
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: "USD",
      minimumFractionDigits: amount > 0 && amount < 0.01 ? 4 : 2,
      maximumFractionDigits: amount > 0 && amount < 0.01 ? 4 : 2,
    }).format(amount);
  }
  return formatTokens(value);
}

function formatReferenceUsd(value: number): string {
  const digits = value > 0 && value < 0.01 ? 4 : 2;
  return `US$${value.toFixed(digits)}`;
}

function rangeLabel(range: AiTimeRange): string {
  const labels: Record<AiTimeRange, string> = {
    today: tr("Today", "今日"),
    "7d": tr("Last 7 days", "近 7 天"),
    "30d": tr("Last 30 days", "近 30 天"),
    recorded: tr("All history", "全部历史"),
  };
  return labels[range];
}

function windowOf(source: Record<string, unknown>, window: "today" | "cumulative"): Record<string, unknown> {
  return asRecord(asRecord(source.usage)[window]);
}

function renderControls(snapshot: AiAnalysisSnapshot): string {
  const modes: Array<[AiViewMode, string, string]> = [
    ["overview", tr("Usage overview", "用量总览"), tr("Totals and source composition", "总量与来源构成")],
    ["models", tr("Model analysis", "模型分析"), tr("Model share and time buckets", "模型占比与分时用量")],
    ["activity", tr("Agent activity", "Agent 活动"), tr("Provider-specific diagnostics", "来源特有诊断")],
  ];
  const ranges: Array<[AiTimeRange, string]> = [
    ["today", tr("Today", "今日")], ["7d", tr("7 days", "7 天")],
    ["30d", tr("30 days", "30 天")], ["recorded", tr("All", "全部")],
  ];
  const measure = snapshot.mode === "models" ? `<div class="ai-measure-picker" role="group" aria-label="${tr("Model measure", "模型统计维度")}"><button type="button" class="ai-measure${snapshot.modelMeasure === "tokens" ? " is-active" : ""}" data-ai-model-measure="tokens">${tr("Tokens", "Token")}</button><button type="button" class="ai-measure${snapshot.modelMeasure === "value" ? " is-active" : ""}" data-ai-model-measure="value">${tr("Equivalent value", "等价价值")}</button></div>` : "";
  return `<section class="ai-analysis-toolbar"><div class="ai-mode-tabs" role="tablist" aria-label="${tr("AI usage observation", "AI 用量观测维度")}">${modes.map(([mode, label, detail]) => `<button type="button" role="tab" aria-selected="${mode === snapshot.mode}" title="${detail}" class="ai-mode-tab${mode === snapshot.mode ? " is-active" : ""}" data-ai-mode="${mode}"><strong>${label}</strong></button>`).join("")}</div>${snapshot.mode === "activity" ? `<span class="ai-current-context">${tr("Current diagnostics · not additive", "当前诊断 · 不可与 Token 总量相加")}</span>` : `<div class="ai-range-picker"><div role="group" aria-label="${tr("Time range", "时间范围")}">${ranges.map(([range, label]) => `<button type="button" class="ai-range${range === snapshot.range ? " is-active" : ""}" data-ai-range="${range}">${label}</button>`).join("")}</div>${measure}</div>`}</section>`;
}

function historyVisualControl(range: AiTimeRange, visual: AiHistoryVisual): string {
  if (range !== "recorded") return "";
  return `<div class="ai-history-visual-row"><span>${tr("Chart", "图表")}</span><div class="ai-history-picker" role="group" aria-label="${tr("History visualization", "历史图表")}"><button type="button" class="ai-history-visual${visual === "bars" ? " is-active" : ""}" data-ai-history-visual="bars">${tr("Bars", "柱状")}</button><button type="button" class="ai-history-visual${visual === "calendar" ? " is-active" : ""}" data-ai-history-visual="calendar">${tr("Activity", "活动日历")}</button></div></div>`;
}

function shortStartedAt(value: unknown): string {
  const date = new Date(String(value ?? ""));
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function horizontalBars(
  title: string, detail: string, totals: Map<string, number>, colors: string[],
  labelFor: (identifier: string) => string = (identifier) => identifier,
  estimates?: Map<string, number>,
  formatValue: (value: number) => string = formatTokens,
  annotations?: (identifier: string) => string,
  summary?: { total: string; context?: string; reference?: PriceReference },
  limit = 8,
): string {
  const ranked = [...totals.entries()].filter(([, value]) => value > 0).sort((left, right) => right[1] - left[1]).slice(0, limit);
  const maximum = Math.max(...ranked.map(([, value]) => value), 1);
  return `<article class="detail-panel ai-ranked-panel"><div class="detail-panel__heading"><div class="ai-ranked-panel__title"><h3>${escapeHtml(title)}</h3>${summary ? `<strong class="ai-range-total">${escapeHtml(summary.total)}</strong>` : ""}</div><aside class="ai-ranked-panel__context"><span>${escapeHtml(summary?.context ?? detail)}</span>${referencePriceTag(summary?.reference)}</aside></div><div class="ai-ranked-bars">${ranked.map(([label, value], index) => {
    const estimate = estimates?.get(label) ?? 0;
    return `<div class="ai-ranked-bar"><div><span class="ai-ranked-bar__identity"><span><i class="chart-dot" style="background:${colors[index % colors.length]}"></i>${escapeHtml(labelFor(label))}</span>${annotations?.(label) ?? ""}</span><span class="ai-ranked-bar__value"><strong>${formatValue(value)}</strong>${estimate > 0 ? `<small>≈ ${formatReferenceUsd(estimate)}</small>` : ""}</span></div><p><i style="background:${colors[index % colors.length]};width:${Math.max(.2, value / maximum * 100)}%"></i></p></div>`;
  }).join("") || `<div class="chart-empty">${tr("Waiting for recorded Token increments.", "等待已记录的 Token 增量。")}</div>`}</div></article>`;
}

function hourLabel(epoch: number): string {
  return new Date(epoch * 1_000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
}

function usageHistory(
  intervals: UsageInterval[], dimension: "source" | "model", range: AiTimeRange,
  window: AnalysisTimeWindow, visual: AiHistoryVisual, undatedTotal = 0, reference?: PriceReference,
): string {
  const hourly = range === "today";
  const calendar = range === "recorded" && visual === "calendar";
  const totals = dimension === "source" ? aggregateBySource(intervals) : aggregateByModel(intervals);
  const ranked = [...totals.entries()].sort((left, right) => right[1] - left[1]).map(([id]) => id);
  // A calendar day's breakdown must retain models outside the all-history top five.
  const visible = calendar ? ranked : ranked.slice(0, 5);
  const colors = dimension === "source" ? SOURCE_COLORS : MODEL_COLORS;
  const series: TimeBucketBarSeries[] = visible.map((id, index) => ({
    id, label: dimension === "model" ? modelLabel(id) : id, color: colors[index % colors.length],
  }));
  const hasOther = totals.size > visible.length;
  if (hasOther) series.push({ id: "__other__", label: tr("Other", "其他"), color: "#7b8794" });
  const valuesByBucket = new Map<number, Map<string, number>>();
  for (const interval of intervals) {
    const date = new Date(interval.epoch * 1_000);
    const epoch = hourly
      ? Math.floor(interval.epoch / window.bucketSeconds) * window.bucketSeconds
      : new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime() / 1_000;
    const values = valuesByBucket.get(epoch) ?? new Map<string, number>();
    const rows = dimension === "source" ? new Map([[interval.source, interval.total]]) : interval.models;
    for (const [id, value] of rows) {
      const target = visible.includes(id) ? id : "__other__";
      values.set(target, (values.get(target) ?? 0) + value);
    }
    valuesByBucket.set(epoch, values);
  }
  const completed = hourly
    ? completeIntervalEpochs(window).map((epoch) => [epoch, valuesByBucket.get(epoch) ?? new Map<string, number>()] as const)
    : completeDailyBuckets(valuesByBucket, range, window);
  const buckets: TimeBucketBarBucket[] = completed.map(([epoch, values]) => ({ epoch, values }));
  if (calendar) {
    return renderDailyActivityCalendar(series, [...valuesByBucket.entries()].map(([epoch, values]) => ({ epoch, values })), {
      title: dimension === "source" ? tr("Daily Agent activity", "按 Agent 的每日活动") : tr("Daily model activity", "按模型的每日活动"),
      detail: tr("Latest year of recorded history", "最近一年的已记录历史"),
      ariaLabel: tr("Daily recorded Token activity", "每日已记录 Token 活动"),
      formatValue: formatTokens,
      endEpoch: window.untilEpoch,
      footnote: undatedTotal > 0
        ? tr(`${formatTokens(undatedTotal)} is included in the range total but has no reliable calendar date, so it is not placed into the calendar.`, `所选总量中另有 ${formatTokens(undatedTotal)} 无可靠日期，因此不强行放入活动日历。`)
        : tr("Each cell is one day. Darker cells mean relatively higher daily usage; hover or focus a cell for its recorded breakdown.", "每格代表一天；颜色越深表示该日相对用量越高，悬停或点选可查看已记录的构成。"),
    });
  }
  const estimated = hourly && intervals.some((interval) => interval.estimated);
  return renderTimeBucketBarChart(series, buckets, {
    title: dimension === "source"
      ? (hourly ? tr("Hourly usage by Agent", "按 Agent 的每小时用量") : tr("Daily usage by Agent", "按 Agent 的每日用量"))
      : (hourly ? tr("Hourly usage by model", "按模型的每小时用量") : tr("Daily usage by model", "按模型的每日用量")),
    detail: `${rangeLabel(range)}${estimated ? ` · ${tr("sampled buckets estimated", "采样桶为估算")}` : ""}${!hourly && valuesByBucket.size > 30 ? ` · ${tr("chart shows latest 30 days", "图表展示最近 30 天")}` : ""}`,
    ariaLabel: hourly ? tr("Hourly recorded Token usage", "每小时已记录 Token 用量") : tr("Daily recorded Token usage", "每日已记录 Token 用量"),
    formatValue: formatTokens,
    mode: "stacked",
    bucketLabel: hourly ? hourLabel : undefined,
    overlay: reference?.byBucket.size ? {
      label: hourly ? tr("≈ cost / hour", "≈ 每小时估算") : tr("≈ cost / day", "≈ 每日估算"),
      color: "#c7792d", values: reference.byBucket, formatValue: formatReferenceUsd,
    } : undefined,
    footnote: hourly
      ? (estimated
        ? tr("Each bar is one hour. Colors are additive components; the thin line is the hourly local price estimate. Sampled or unlocated usage is placed in the statistics-start hour and marked estimated.", "每根柱代表一个小时，颜色表示总量中的组成，细线是每小时本地参考价估算；采样或无法定位的用量归入统计开始所在小时，并标记为估算。")
        : tr("Each bar is one recorded hourly total. Colors are additive components; the thin line is the hourly local price estimate.", "每根柱是一个已记录的小时总量，颜色表示总量中的组成；细线是每小时本地参考价估算。"))
      : undatedTotal > 0
      ? tr(
        `${formatTokens(undatedTotal)} is included in the range total but has no reliable calendar date, so it is not placed into a daily bar.`,
        `所选总量中另有 ${formatTokens(undatedTotal)} 无可靠日期，因此不强行放入每日柱状图。`,
      )
      : tr("Each bar is one recorded daily total. Colors are additive components of that total; the thin line is the available local price estimate.", "每根柱是一个已记录的每日总量，颜色表示总量中的组成；细线是可用本地参考价的估算。"),
  });
}

function referencePriceTag(reference: PriceReference | undefined): string {
  if (!reference) return "";
  return `<span class="ai-reference-price" aria-label="${escapeHtml(tr("Local price estimate, not an invoice", "本地参考估算，不是账单"))}">≈ ${formatReferenceUsd(reference.costUsd)}</span>`;
}

function codexCallerPanel(sources: Record<string, unknown>[], range: AiTimeRange, window: AnalysisTimeWindow): string {
  const totals = projectCodexCallers(sources, range, window);
  const total = [...totals.values()].reduce((sum, tokens) => sum + tokens, 0);
  if (!total) {
    const hasCallerHistory = sources.some((source) =>
      asArray(asRecord(source.history).daily).some((row) => asArray(row.codex_callers).length > 0));
    if (!hasCallerHistory) return "";
  }
  const label = (id: string): string => {
    if (id === "__unattributed__") return tr("Caller not recorded", "未标明调用方");
    if (id === "__other__") return tr("Other callers", "其他调用方");
    return id;
  };
  const formatValue = (tokens: number): string => {
    const share = 100 * tokens / total;
    return `${formatTokens(tokens)} · ${share < 0.1 ? "≤0.1%" : `${share.toFixed(1)}%`}`;
  };
  return horizontalBars(
    tr("Codex usage by caller", "按 Codex 调用方的用量"),
    rangeLabel(range), totals, SOURCE_COLORS, label, undefined, formatValue, undefined,
    { total: formatTokens(total), context: `${rangeLabel(range)} · ${tr("Session origin and isolated receipts", "会话来源与隔离回执")}` },
    totals.size,
  );
}

function renderOverview(usage: ProjectedUsage, providerSources: Record<string, unknown>[], range: AiTimeRange, window: AnalysisTimeWindow, visual: AiHistoryVisual): string {
  const sources = usage.sourceTotals;
  const selectedTotal = [...sources.values()].reduce((sum, value) => sum + value, 0);
  const reference = projectPriceReference(providerSources, usage, range, window);
  return `<section class="ai-view-panel">${horizontalBars(tr("Usage by Agent", "按 Agent 的用量"), rangeLabel(range), sources, SOURCE_COLORS, undefined, undefined, undefined, (id) => modelReferenceAnnotations(providerSources, usage, range, "source", id) + performanceAnnotations(providerSources, "source", id, range), { total: formatTokens(selectedTotal), context: `${rangeLabel(range)} · ${sources.size} ${tr("Agents", "个 Agent")}`, reference })}${codexCallerPanel(providerSources, range, window)}${historyVisualControl(range, visual)}${usageHistory(usage.intervals, "source", range, window, visual, usage.undatedTotal, reference)}</section>`;
}

function valueHistory(reference: PriceReference, range: AiTimeRange, window: AnalysisTimeWindow, visual: AiHistoryVisual): string {
  const hourly = range === "today";
  const calendar = range === "recorded" && visual === "calendar";
  const ranked = [...reference.byModel.entries()].sort((left, right) => right[1] - left[1]).map(([id]) => id);
  const visible = calendar ? ranked : ranked.slice(0, 5);
  const hasOther = reference.byModel.size > visible.length;
  const series: TimeBucketBarSeries[] = visible.map((id, index) => ({ id, label: modelLabel(id), color: MODEL_COLORS[index % MODEL_COLORS.length] }));
  if (hasOther) series.push({ id: "__other__", label: tr("Other", "其他"), color: "#7b8794" });
  const valuesByBucket = new Map<number, Map<string, number>>();
  for (const [epoch, rows] of reference.byBucketModel) {
    const values = new Map<string, number>();
    for (const [id, value] of rows) {
      const target = visible.includes(id) ? id : "__other__";
      values.set(target, (values.get(target) ?? 0) + value);
    }
    valuesByBucket.set(epoch, values);
  }
  const completed = hourly
    ? completeIntervalEpochs(window).map((epoch) => [epoch, valuesByBucket.get(epoch) ?? new Map<string, number>()] as const)
    : completeDailyBuckets(valuesByBucket, range, window);
  const buckets = completed.map(([epoch, values]) => ({ epoch, values }));
  if (calendar) {
    return renderDailyActivityCalendar(series, [...valuesByBucket.entries()].map(([epoch, values]) => ({ epoch, values })), {
      title: tr("Daily equivalent value by model", "按模型的每日等价价值"),
      detail: tr("Latest year of recorded history", "最近一年的已记录历史"),
      ariaLabel: tr("Daily equivalent API value", "每日等价 API 价值"),
      formatValue: formatReferenceUsd,
      endEpoch: window.untilEpoch,
      footnote: tr("Only model rows with an available local reference are included. This is not a provider invoice.", "仅包含有本地参考价的模型行；这不是供应商账单。"),
    });
  }
  return renderTimeBucketBarChart(series, buckets, {
    title: hourly ? tr("Hourly equivalent value by model", "按模型的每小时等价价值") : tr("Daily equivalent value by model", "按模型的每日等价价值"),
    detail: `${rangeLabel(range)}${!hourly && valuesByBucket.size > 30 ? ` · ${tr("chart shows latest 30 days", "图表展示最近 30 天")}` : ""}`,
    ariaLabel: hourly ? tr("Hourly equivalent API value", "每小时等价 API 价值") : tr("Daily equivalent API value", "每日等价 API 价值"),
    formatValue: formatReferenceUsd,
    mode: "stacked",
    bucketLabel: hourly ? hourLabel : undefined,
    footnote: hourly
      ? tr("Each bar is one hourly local price estimate derived from that hour's priced Token composition. This is not a provider invoice.", "每根柱是根据该小时可计价 Token 构成换算的本地参考价估算；这不是供应商账单。")
      : tr("Only model rows with an available local reference are included. This is not a provider invoice.", "仅包含有本地参考价的模型行；这不是供应商账单。"),
  });
}

function renderModels(usage: ProjectedUsage, providerSources: Record<string, unknown>[], range: AiTimeRange, window: AnalysisTimeWindow, visual: AiHistoryVisual, measure: AiModelMeasure): string {
  const models = usage.modelTotals;
  const selectedTotal = [...models.values()].reduce((sum, value) => sum + value, 0);
  const reference = projectPriceReference(providerSources, usage, range, window);
  if (measure === "value") {
    const values = reference?.byModel ?? new Map<string, number>();
    const total = reference?.costUsd ?? 0;
    return `<section class="ai-view-panel">${total > 0
      ? `${horizontalBars(tr("Equivalent value by model", "按模型的等价价值"), rangeLabel(range), values, MODEL_COLORS, modelLabel, undefined, formatReferenceUsd, (id) => modelReferenceAnnotations(providerSources, usage, range, "model", id) + performanceAnnotations(providerSources, "model", id, range), { total: `≈ ${formatReferenceUsd(total)}` })}${historyVisualControl(range, visual)}${valueHistory(reference!, range, window, visual)}`
      : `<article class="detail-panel ai-analysis-state"><p>${tr("No model rows in this range have an available price reference.", "所选时段没有可用参考价的模型行。")}</p></article>`}</section>`;
  }
  return `<section class="ai-view-panel">${horizontalBars(tr("Model composition", "模型构成"), rangeLabel(range), models, MODEL_COLORS, modelLabel, undefined, undefined, (id) => modelReferenceAnnotations(providerSources, usage, range, "model", id) + performanceAnnotations(providerSources, "model", id, range), { total: formatTokens(selectedTotal) })}${historyVisualControl(range, visual)}${usageHistory(usage.intervals, "model", range, window, visual, usage.undatedTotal)}</section>`;
}

/** Keep diagnostic hints visible at window edges without changing metric state. */
export function bindAiActivityHints(root: ParentNode): void {
  root.querySelectorAll<HTMLButtonElement>(".ai-activity-hint").forEach((hint) => {
    const tooltip = hint.querySelector<HTMLElement>(".ai-activity-tooltip");
    if (!tooltip) return;
    const place = () => {
      delete hint.dataset.dismissed;
      const anchor = hint.getBoundingClientRect();
      const box = tooltip.getBoundingClientRect();
      const top = anchor.bottom + 6 + box.height <= window.innerHeight - 12
        ? anchor.bottom + 6 : Math.max(12, anchor.top - box.height - 6);
      tooltip.style.left = `${Math.max(12, Math.min(anchor.right - box.width, window.innerWidth - box.width - 12))}px`;
      tooltip.style.top = `${top}px`;
    };
    hint.addEventListener("mouseenter", place);
    hint.addEventListener("focus", place);
    hint.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        hint.dataset.dismissed = "true";
        event.preventDefault();
        event.stopPropagation();
      }
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        tooltip.scrollTop += event.key === "ArrowDown" ? 40 : -40;
      }
    });
  });
}

function activityDetailGroup(group: Record<string, unknown>): string {
  const title = localized(group.title);
  const badge = localized(group.badge);
  const metrics = asArray(group.metrics);
  const explanations = [badge, ...metrics.map((metric) => {
    const detail = localized(metric.detail);
    return detail ? `${localized(metric.label)}: ${detail}` : "";
  }), localized(group.note)].filter(Boolean).join("\n\n");
  const hint = explanations ? `<button type="button" class="ai-activity-hint" aria-label="${escapeHtml(title + "\n" + explanations)}"><span aria-hidden="true">ⓘ</span><span class="ai-activity-tooltip" aria-hidden="true">${escapeHtml(explanations)}</span></button>` : "";
  return `<section class="ai-activity-group"><header><h3>${escapeHtml(title)}</h3><span title="${escapeHtml(badge)}">${escapeHtml(badge)}</span>${hint}</header><dl>${metrics.map((metric) => {
    const label = localized(metric.label);
    const detail = localized(metric.detail);
    return `<div><dt title="${escapeHtml(detail)}" aria-label="${escapeHtml([label, detail].filter(Boolean).join(": "))}">${escapeHtml(label)}</dt><dd>${formatMetric(metric.value, metric.unit)}</dd></div>`;
  }).join("")}</dl></section>`;
}

function providerDetails(source: Record<string, unknown>, providerPanels: ReadonlyMap<string, boolean>): string {
  const sourceId = String(source.source_id ?? "");
  const open = providerPanels.get(sourceId) === true;
  const today = windowOf(source, "today");
  const cumulative = windowOf(source, "cumulative");
  const groups = performanceDisplayGroups(asArray(source.details));
  const started = shortStartedAt(today.started_at);
  const todaySource = [started ? tr(`since ${started}`, `${started} 起`) : "", localized(today.detail)].filter(Boolean).join(" · ");
  return `<details class="ai-provider-panel" data-ai-provider-id="${escapeHtml(sourceId)}"${open ? " open" : ""}><summary title="${escapeHtml(todaySource)}"><strong title="${escapeHtml(String(source.collection_method ?? ""))}">${escapeHtml(source.label ?? source.source_id)}</strong><span><small>${tr("Today", "今日")}</small><strong>${today.available ? formatTokens(today.tokens) : "—"}</strong></span><span><small>${tr("Cumulative", "累计")}</small><strong>${cumulative.available ? formatTokens(cumulative.tokens) : "—"}</strong></span></summary><div class="ai-provider-body">${todaySource ? `<p class="ai-provider-basis">${escapeHtml(todaySource)}</p>` : ""}${groups.map(activityDetailGroup).join("")}</div></details>`;
}

function renderActivity(providerSources: Record<string, unknown>[], providerPanels: ReadonlyMap<string, boolean>): string {
  return `<section class="ai-view-panel"><div class="ai-provider-list" aria-label="${tr("Provider snapshots", "来源快照")}">${providerSources.map((source) => providerDetails(source, providerPanels)).join("") || `<div class="chart-empty">${tr("No AI usage provider available.", "暂无可用的 AI 用量来源。")}</div>`}</div></section>`;
}

function analysisBody(snapshot: AiAnalysisSnapshot, providerSources: Record<string, unknown>[]): string {
  if (snapshot.mode === "activity") return renderActivity(providerSources, snapshot.providerPanels);
  if (snapshot.loading && !snapshot.points.length) return `<article class="detail-panel ai-analysis-state"><span class="pulse"></span><p>${tr("Loading recorded Token usage…", "正在读取已记录的 Token 用量…")}</p></article>`;
  if (snapshot.error) return `<article class="detail-panel ai-analysis-state ai-analysis-state--error"><strong>${tr("Recorded metrics unavailable", "暂时无法读取历史指标")}</strong><p>${escapeHtml(snapshot.error)}</p></article>`;
  const usage = projectUsage(snapshot.points, providerSources, snapshot.range, snapshot.window);
  return snapshot.mode === "overview"
    ? renderOverview(usage, providerSources, snapshot.range, snapshot.window, snapshot.historyVisual)
    : renderModels(usage, providerSources, snapshot.range, snapshot.window, snapshot.historyVisual, snapshot.modelMeasure);
}

function sourceRow(source: SourceProjection): string {
  return `<li class="source-row"><span class="source-state source-state--${escapeHtml(source.status)}"></span><span class="source-main"><strong>${escapeHtml(source.label)}</strong><small>${escapeHtml(source.kind)}</small></span><span class="source-status">${escapeHtml(source.status)}</span></li>`;
}

function aiUsageDiagnostics(projection: AgentProjection, resource: ResourceProjection, sources: SourceProjection[]): AttentionDiagnostic[] {
  const diagnostics: AttentionDiagnostic[] = [];
  const collectors = projection.infra.collectors ?? [];
  const collectorBySource = new Map(collectors.map((collector) => [collector.capability.source_id, collector]));
  for (const source of sources) {
    if (!source.enabled || ["ok", "waiting", "baseline", "disabled"].includes(source.status)) continue;
    const collector = collectorBySource.get(source.id);
    diagnostics.push({
      id: source.id,
      level: "degraded",
      subject: source.label,
      title: tr("Usage metadata could not be collected", "无法采集用量元数据"),
      current: tr(`status ${source.status}${collector?.error_kind ? ` · ${collector.error_kind}` : ""}`, `状态 ${source.status}${collector?.error_kind ? ` · ${collector.error_kind}` : ""}`),
      basis: tr("Three consecutive collection failures are required before this source is marked unavailable.", "连续 3 次采集失败后，才会将该来源标记为不可用。"),
      action: tr("Confirm the local Agent and its metadata store are available; Sentinel never reads prompts or response bodies.", "确认本地 Agent 及其元数据存储可用；Sentinel 不会读取提示词或响应正文。"),
    });
  }
  if (!diagnostics.length && !["ok", "healthy", "waiting"].includes(String(resource.status))) {
    diagnostics.push({
      id: "ai-usage-status",
      level: "degraded",
      subject: tr("AI usage", "AI 用量"),
      title: tr("No provider currently has a usable usage snapshot", "当前没有来源提供可用的用量快照"),
      current: tr(`resource status ${resource.status}`, `资源状态 ${resource.status}`),
      action: tr("Check the collector rows below and refresh after the local Agent writes new metadata.", "检查下方采集来源，并在本地 Agent 写入新元数据后刷新。"),
    });
  }
  return diagnostics;
}

export function renderAiUsageResourcePage(projection: AgentProjection, resource: ResourceProjection, sources: SourceProjection[], snapshot: AiAnalysisSnapshot): string {
  const providerSources = asArray(asRecord(projection.infra.ai_usage).sources);
  const diagnostics = renderAttentionDiagnostics(aiUsageDiagnostics(projection, resource, sources));
  return `<section class="resource-section resource-section--detail ai-usage-page${snapshot.mode === "activity" ? " ai-activity-page" : ""}"><div class="section-heading"><h2>${tr("AI usage", "AI 用量")}</h2><div class="ai-resource-meta"><button type="button" class="button button--subtle ai-methodology-link" data-ai-methodology>${tr("Methods & estimates", "口径与估算")}</button></div></div>${diagnostics}<section class="network-detail">${renderCurrentSummary(providerSources, sources)}${renderControls(snapshot)}${analysisBody(snapshot, providerSources)}<article class="sources-card sources-card--footer"><div class="sources-card__heading"><h3>${tr("Collector sources", "采集数据源")}</h3><span>${sources.length}</span></div><ul>${sources.map(sourceRow).join("")}</ul></article></section></section>`;
}

function modelReferenceAnnotations(
  providerSources: Record<string, unknown>[], usage: ProjectedUsage, range: AiTimeRange,
  dimension: "source" | "model", identifier: string,
): string {
  const labels: Record<string, string> = {
    trial: tr("Trial", "试用"),
    free: tr("Free tier", "免费版"),
    rollout: tr("Suspected rollout", "疑似灰度"),
    base: tr("Base estimate", "本体估算"),
  };
  return providerSources.flatMap((source) => {
    if (dimension === "source" && source.source_id !== identifier) return [];
    const totals = modelTotalsForSource(source, usage, range);
    const models = asArray(source.models).filter((model) => {
      const id = canonicalModelId(model.id);
      return (totals.get(id) ?? 0) > 0 && (dimension === "source" || id === identifier);
    });
    const groups = new Map<string, Record<string, unknown>[]>();
    for (const model of models) {
      const reference = asRecord(model.price_reference);
      const kind = reference.marker_kind === "trial" || reference.marker_kind === "free" ? reference.marker_kind
        : reference.suspected_rollout === true ? "rollout"
        : dimension === "model" && reference.match === "base-reference" && !["effort", "context"].includes(String(reference.marker_kind)) ? "base" : null;
      if (!kind) continue;
      const variants = groups.get(kind) ?? [];
      variants.push(model);
      groups.set(kind, variants);
    }
    return Array.from(groups, ([kind, variants]) => {
      const label = labels[kind];
      const count = dimension === "source" ? ` ${variants.length}` : "";
      const lines = variants.map((model) => {
        const reference = asRecord(model.price_reference);
        const pricing = reference.available !== true
          ? tr(`No dated price for ${reference.model}; remains unpriced.`, `${reference.model} 没有适用日期的价格，保持未计价。`)
          : reference.match === "exact"
          ? tr("Uses this variant's exact catalog price.", "使用目录内该变体的精确价格。")
          : tr(`Estimated using ${reference.model}'s dated public text API price.`, `按 ${reference.model} 适用日期的公开文本 API 价格参考估算。`);
        return `${source.label ?? source.source_id} · ${model.id}\n${pricing}`;
      });
      const caveat = kind === "trial" || kind === "free"
        ? tr(`“${label}” is a model-name marker, not a zero API reference value. Actual charges depend on provider terms. Raw model IDs and Token totals are preserved.`, `“${label}”来自名称标记，不代表 API 参考价值为零；实际扣费以供应商为准。原始模型名与 Token 统计保持不变。`)
        : tr("A suffix suggests a variant; it does not confirm the backend model or actual billing. Raw model IDs and Token totals are preserved.", "后缀只提示可能存在变体，不能确认后端模型或实际同价；原始模型名与 Token 统计保持不变。");
      const scopeNote = dimension === "source"
        ? tr(`${label} models used in the selected range; not a request count.`, `当前所选时段使用过的${label}模型数，不是请求数。`) : "";
      const hint = [label + count, scopeNote, ...lines, caveat].filter(Boolean).join("\n");
      return `<button type="button" class="ai-performance-tag ai-model-reference-tag${kind === "rollout" ? " ai-model-reference-tag--rollout" : ""}" aria-label="${escapeHtml(hint)}">${escapeHtml(label + count)}<span class="ai-performance-tooltip" aria-hidden="true"><b>${escapeHtml(label)}</b>${scopeNote ? `<span>${escapeHtml(scopeNote)}</span>` : ""}${lines.map((line) => `<span>${escapeHtml(line).replace(/\n/g, "<br>")}</span>`).join("")}<span>${escapeHtml(caveat)}</span></span></button>`;
    });
  }).join("");
}

const PERFORMANCE_GROUP_IDS = new Set([
  "turn-performance", "request-performance", "estimated-stream-performance", "client-stream-performance",
]);

function performanceMetric(group: Record<string, unknown>, unit: string, id?: string): Record<string, unknown> | undefined {
  return asArray(group.metrics).find((metric) => metric.unit === unit && (!id || metric.id === id)
    && typeof metric.value === "number" && Number.isFinite(metric.value) && metric.value >= 0);
}

function performanceDisplayGroups(groups: Record<string, unknown>[], window?: AnalysisTimeWindow): Record<string, unknown>[] {
  const byModel = new Map<string, Record<string, unknown>[]>();
  const recordedEpoch = (group: Record<string, unknown>) => new Date(String(asRecord(group.sample).recorded_at ?? "")).getTime() / 1000;
  for (const group of groups) {
    if (!PERFORMANCE_GROUP_IDS.has(String(group.id))) continue;
    const epoch = recordedEpoch(group);
    if (!Number.isFinite(epoch) || (window && (epoch < window.sinceEpoch || epoch > window.untilEpoch))) continue;
    const model = String(asRecord(group.sample).model ?? "unknown");
    byModel.set(model, [...(byModel.get(model) ?? []), group]);
  }
  const visible: Record<string, unknown>[] = [];
  for (const samples of byModel.values()) {
    samples.sort((a, b) => recordedEpoch(b) - recordedEpoch(a)
      || Number(b.id === "client-stream-performance") - Number(a.id === "client-stream-performance")
      || Number(b.id === "request-performance") - Number(a.id === "request-performance"));
    const stream = samples.find((group) => ["estimated-stream-performance", "client-stream-performance"].includes(String(group.id))
      && performanceMetric(group, "tokens/s"));
    if (stream) visible.push({ ...stream, metrics: [performanceMetric(stream, "tokens/s")!] });
    // A matching finish time alone does not make turn-level latency a request latency.
    const latency = stream
      ? [stream, ...samples.filter((group) => group.id === "request-performance" && recordedEpoch(group) === recordedEpoch(stream))]
        .find((group) => performanceMetric(group, "seconds", "first-token-latency"))
      : samples.find((group) => performanceMetric(group, "seconds", "first-token-latency"));
    if (!latency) continue;
    const note = stream
      ? { en: "Source-reported first-output delay for the same request as this stream-rate sample.", zh: "来源记录的首输出等待，与流速来自同一次请求。" }
      : latency.id === "turn-performance"
      ? { en: "Source-reported first-output delay for the latest completed turn. This sample has no usable stream rate.", zh: "来源记录的最近完成轮次的首输出等待；该样本没有可用流速。" }
      : { en: "Source-reported first-output delay for the latest request. This sample has no usable stream rate.", zh: "来源记录的最近请求的首输出等待；该样本没有可用流速。" };
    visible.push({ id: "first-token-performance", title: { en: "First token delay", zh: "首 Token 延迟" }, note,
      badge: latency.badge, sample: latency.sample,
      metrics: [{ ...performanceMetric(latency, "seconds", "first-token-latency")!, label: { en: "First token delay", zh: "首 Token 延迟" }, detail: note }] });
  }
  return [...visible, ...groups.filter((group) => !PERFORMANCE_GROUP_IDS.has(String(group.id)))];
}

function performanceAnnotations(providerSources: Record<string, unknown>[], dimension: "source" | "model", identifier: string, range: AiTimeRange): string {
  // Samples are live metadata; do not freeze their cutoff at a cached history query.
  const window = analysisTimeWindow(range);
  const labels: Record<string, string> = {
    "estimated-stream-performance": tr("Estimated stream", "估算流速"),
    "client-stream-performance": tr("Client stream", "客户端流速"),
    "first-token-performance": tr("First token delay", "首 Token 延迟"),
  };
  const annotations = providerSources.flatMap((source) => {
    if (dimension === "source" && source.source_id !== identifier) return [];
    const sourceLabel = String(source.label ?? source.source_id ?? "");
    const tags = performanceDisplayGroups(asArray(source.details), window).flatMap((group) => {
      const label = labels[String(group.id)];
      if (!label) return [];
      const sample = asRecord(group.sample);
      const model = canonicalModelId(sample.model);
      if (dimension === "model" && (!model || model === "mixed" || model === "unknown" || model !== identifier)) return [];
      const rate = asArray(group.metrics)[0];
      if (!rate || typeof rate.value !== "number" || !Number.isFinite(rate.value) || rate.value < 0) return [];
      const recorded = new Date(String(sample.recorded_at ?? ""));
      const recordedEpoch = recorded.getTime() / 1_000;
      if (!Number.isFinite(recordedEpoch) || recordedEpoch < window.sinceEpoch || recordedEpoch > window.untilEpoch) return [];
      const recordedLabel = recorded.toLocaleString();
      const context = `${sourceLabel} · ${model}`;
      const value = formatMetric(rate.value, rate.unit);
      const hint = [context, `${tr("Latest recorded sample", "最近样本")} · ${recordedLabel}`, `${label} ${value}`].join("\n");
      return [{ model: model || "unknown", html: `<button type="button" class="ai-performance-tag" aria-label="${escapeHtml(hint)}"><span>${escapeHtml(label)}</span><b>${escapeHtml(value)}</b><span class="ai-performance-tooltip" aria-hidden="true"><b>${escapeHtml(context)}</b><time>${escapeHtml(recordedLabel)}</time></span></button>` }];
    });
    if (!tags.length) return [];
    const byModel = new Map<string, string[]>();
    for (const tag of tags) byModel.set(tag.model, [...(byModel.get(tag.model) ?? []), tag.html]);
    return [...byModel.entries()].map(([model, values]) => `<span class="ai-performance-source"><small>${escapeHtml(dimension === "source" ? modelLabel(model) : sourceLabel)}</small>${values.join("")}</span>`);
  });
  return annotations.length ? `<span class="ai-performance-samples"><small>${tr("Latest sample", "最近样本")}</small>${annotations.join("")}</span>` : "";
}

function renderCurrentSummary(providerSources: Record<string, unknown>[], sources: SourceProjection[]): string {
  const today = providerSources.reduce((sum, source) => sum + number(windowOf(source, "today").tokens), 0);
  const cumulative = providerSources.reduce((sum, source) => sum + number(windowOf(source, "cumulative").tokens), 0);
  const online = sources.filter((source) => source.enabled && source.status === "ok").length;
  return `<section class="ai-usage-summary"><article><p>${tr("Observed today", "今日已观测")}</p><strong>${formatTokens(today)}</strong><small>${tr("Available source windows combined", "合并当前可用来源窗口")}</small></article><article><p>${tr("Local history total", "本机历史总量")}</p><strong>${formatTokens(cumulative)}</strong><small>${tr("All readable local records · not billing", "全部可读本地记录 · 非账单")}</small></article><article><p>${tr("Collector coverage", "采集覆盖")}</p><strong>${online} / ${sources.length}</strong><small>${tr("sources online", "个来源在线")}</small></article></section>`;
}
