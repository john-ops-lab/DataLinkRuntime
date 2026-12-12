/** 左侧 Adapter Catalog：高密度行式导航 + 新建表单（M3.1 §7，业务合同仍沿用 M1）。 */

import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Alert, Button, Checkbox, Dropdown, Empty, Form, Input, Popover, Radio, Select, Tooltip } from "antd";
import type { InputRef } from "antd";
import { ExclamationCircleOutlined, QuestionCircleOutlined, ReloadOutlined } from "@ant-design/icons";
import {
  DrawerForm,
  ProForm,
} from "@ant-design/pro-components";
import { useTranslation } from "react-i18next";
import "./workbench-ux.css";

import { adapterAccessLevel } from "../adapter-access";
import { useOverlayFocus } from "../hooks/useOverlayFocus";
import { LANGUAGE_LABELS } from "../languages";
import type { EventSubscription } from "../subscription-types";
import { eventNeedsAttention, eventStatusKey } from "../event-trigger";
import { ADAPTER_BATCH_LIMIT, type AdapterBatchAction, type AdapterBatchTarget } from "../adapter-batch-types";
import type {
  AccountPrincipal,
  Adapter,
  AdapterLanguage,
  AdapterType,
  Worker,
} from "../types";

type AdapterMode = "manual" | "schedule" | "event" | "webhook";
type RuntimeFilter = "all" | "running" | "stopped";

const STATUS_FILTERS = {
  all: { runtime: "all", eventAttention: false },
  running: { runtime: "running", eventAttention: false },
  stopped: { runtime: "stopped", eventAttention: false },
  eventAttention: { runtime: "all", eventAttention: true },
  runningEventAttention: { runtime: "running", eventAttention: true },
  stoppedEventAttention: { runtime: "stopped", eventAttention: true },
} satisfies Record<string, { runtime: RuntimeFilter; eventAttention: boolean }>;

type AdapterStatusFilter = keyof typeof STATUS_FILTERS;

interface CreateAdapterValues {
  name: string;
  description: string;
  language: AdapterLanguage;
  adapterType: AdapterType | "event" | "schedule";
}

interface CatalogFilterValues {
  search: string;
  mode: AdapterMode | "all";
  status: AdapterStatusFilter;
}

const DEFAULT_CREATE_ADAPTER_VALUES: CreateAdapterValues = {
  name: "",
  description: "",
  language: "python",
  adapterType: "task",
};

const DEFAULT_FILTERS: CatalogFilterValues = { search: "", mode: "all", status: "all" };

interface AdapterCatalogProps {
  adapters: Adapter[];
  selectedId: number | null;
  // Interaction lock: while a mutation is in flight, switching adapters and
  // starting a new create are disabled so state cannot be mixed across adapters.
  busy: boolean;
  onSelect: (adapter: Adapter) => void;
  // Returns true only when the adapter was actually created; the form is cleared
  // and closed only on real success, so failures keep the user's input editable.
  onCreate: (
    name: string,
    description: string,
    language: AdapterLanguage,
    adapterType: AdapterType,
    initialMode?: "event" | "schedule",
  ) => Promise<boolean>;
  // Version lists are loaded only for selected Adapters. Known id -> seq
  // mappings are cached by App; unknown ids stay explicit as #id instead of
  // causing one list request per Catalog row.
  versionSeqById: Map<number, number>;
  // Loaded once by App and shared with Worker status/settings/Catalog. This
  // keeps Worker names visible without a per-Adapter request.
  workers: Worker[];
  // M5.5.9：列表项三点菜单——“设置”直接进入该 Adapter 设置；“复制”进入 Clone 流程。
  onOpenSettings: (adapter: Adapter) => void;
  onClone: (adapter: Adapter) => void;
  onPortable?: (adapter: Adapter, mode: "exportAdapter" | "saveTemplate") => void;
  onImport?: () => void;
  onBrowseTemplates?: () => boolean;
  onRefresh: () => Promise<void>;
  accountPrincipal?: AccountPrincipal;
  eventSubscriptions?: Map<number, EventSubscription>;
  eventLoading?: boolean;
  eventError?: string | null;
  eventIntentAdapterId?: number | null;
  onBatchPrepare?: (action: AdapterBatchAction, targets: AdapterBatchTarget[]) => Promise<void>;
  batchBusy?: boolean;
  hasBatchOperation?: boolean;
  onShowBatchOperation?: () => void;
}

function versionLabel(
  versionId: number,
  serverSeq: number | null | undefined,
  versionSeqById: Map<number, number>,
): string {
  const seq = serverSeq ?? versionSeqById.get(versionId);
  return seq === undefined ? `#${versionId}` : `v${seq}`;
}

function catalogRuntimeStatus(adapter: Adapter): {
  dot: "running" | "stopped";
  label: string;
  fact: string;
} {
  // M5.5.10：主界面不展示内部 Execution #N，只保留用户可见状态。
  if (adapter.adapter_type === "task") {
    if (adapter.running_execution_id != null) {
      return { dot: "running", label: "running", fact: "running" };
    }
    const label = adapter.runtime_locked
      ? adapter.run_mode === "schedule" ? "scheduledRunning" : "subscriptionLocked"
      : "idle";
    return { dot: adapter.runtime_locked ? "running" : "stopped", label, fact: label };
  }
  if (adapter.running_execution_id != null) {
    return { dot: "running", label: "calling", fact: "calling" };
  }
  const label = adapter.runtime_locked ? "receiving" : "stopped";
  return { dot: adapter.runtime_locked ? "running" : "stopped", label, fact: label };
}

function catalogDetails(
  adapter: Adapter,
  runtimeStatus: ReturnType<typeof catalogRuntimeStatus>,
  versionSeqById: Map<number, number>,
  workersById: Map<number, Worker>,
  translate: (key: string, options?: Record<string, unknown>) => string,
  modeSummary?: string,
): { warning?: string; full: string } {
  const workerId = adapter.runtime_worker_id;
  const worker = workerId == null ? undefined : workersById.get(workerId);
  const warning = worker !== undefined && worker.status !== "online" ? translate("catalog.workerOffline") : undefined;
  const workerLabel = workerId == null ? translate("catalog.workerNotConfigured")
    : worker === undefined ? translate("catalog.workerUnknown", { id: workerId })
      : translate("catalog.workerNamed", { name: worker.name });
  const language = LANGUAGE_LABELS[adapter.language];
  const status = translate(`catalog.${runtimeStatus.label}`);
  let summary = modeSummary;
  if (summary === undefined && adapter.adapter_type === "task") {
    summary = translate("catalog.taskSubtitle", {
      type: `[${translate("types.task")}]`,
      language,
      mode: translate(`catalog.${adapter.run_mode === "schedule" ? "schedule" : "manual"}`),
      status,
    });
  } else if (summary === undefined) {
    const revision = adapter.latest_version_id == null ? translate("catalog.notSaved")
      : translate("catalog.saved", { version: versionLabel(adapter.latest_version_id, null, versionSeqById) });
    summary = translate("catalog.webhookSubtitle", {
      type: `[${translate("types.webhook")}]`, language, status, revision,
    });
  }
  return { warning, full: [summary, warning, workerLabel, adapter.description.trim()].filter(Boolean).join(" · ") };
}

function relationshipLabel(
  adapter: Adapter,
  principal: AccountPrincipal | undefined,
  translate: (key: string, options?: Record<string, unknown>) => string,
): string {
  const level = adapterAccessLevel(adapter, principal);
  if (level === "owner") {
    return translate("access.mine");
  }
  if (level === "edit") {
    return translate("access.sharedEdit");
  }
  if (level === "read") {
    return translate("access.sharedRead");
  }
  if (adapter.owner_user_id == null) {
    return translate("access.systemAdmin");
  }
  return translate("access.adminAll");
}

export default function AdapterCatalog({
  adapters,
  selectedId,
  busy,
  onSelect,
  onCreate,
  versionSeqById,
  workers,
  onOpenSettings,
  onClone,
  onPortable,
  onImport,
  onBrowseTemplates,
  onRefresh,
  accountPrincipal,
  eventSubscriptions,
  eventLoading = false,
  eventError,
  eventIntentAdapterId,
  onBatchPrepare,
  batchBusy = false,
  hasBatchOperation = false,
  onShowBatchOperation,
}: AdapterCatalogProps) {
  const { t } = useTranslation(["adapter", "common"]);
  const [creating, setCreating] = useState(false);
  const createNameRef = useRef<InputRef>(null);
  const [createForm] = ProForm.useForm<CreateAdapterValues>();
  const createMode = Form.useWatch("adapterType", createForm);
  const [filters, setFilters] = useState<CatalogFilterValues>(DEFAULT_FILTERS);
  const [submitting, setSubmitting] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [batchSelecting, setBatchSelecting] = useState(false);
  const [batchSelection, setBatchSelection] = useState<number[]>([]);
  const [batchLimitReached, setBatchLimitReached] = useState(false);
  const restoreFocus = useOverlayFocus(creating, '[data-testid="show-create-form"], a[href="/adapters"]');
  const workersById = new Map(workers.map((worker) => [worker.id, worker]));

  useEffect(() => {
    if (creating) {
      createForm.setFieldsValue(DEFAULT_CREATE_ADAPTER_VALUES);
    }
  }, [createForm, creating]);

  function handleCreateDialogKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "Tab") return;
    const controls = [...event.currentTarget.querySelectorAll<HTMLElement>(
      'button, input, textarea, select, a[href], [tabindex]',
    )].filter((element) => element.tabIndex >= 0
      && element.getClientRects().length > 0
      && !element.matches(':disabled, [aria-disabled="true"], [aria-hidden="true"]'));
    const first = controls[0];
    const last = controls.at(-1);
    if (first === undefined || last === undefined) return;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus({ preventScroll: true });
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus({ preventScroll: true });
    }
  }

  async function handleCreate(values: CreateAdapterValues): Promise<boolean> {
    const trimmed = values.name.trim();
    if (!trimmed || busy || submitting) {
      return false;
    }
    setSubmitting(true);
    try {
      const extra = values.adapterType === "event" || values.adapterType === "schedule" ? [values.adapterType] as const : [];
      const created = await onCreate(
        trimmed,
        values.description,
        values.language,
        values.adapterType === "webhook" ? "webhook" : "task",
        ...extra,
      );
      if (created) {
        createForm.resetFields();
        setCreating(false);
      }
      return created;
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRefresh(): Promise<void> {
    if (busy || refreshing) {
      return;
    }
    setRefreshing(true);
    try {
      await onRefresh();
    } finally {
      setRefreshing(false);
    }
  }

  const keyword = filters.search.trim().toLowerCase();
  const inView = adapters.filter((adapter) => !adapter.archived_at);
  const eventFiltersReady = !eventLoading && !eventError;
  const { runtime, eventAttention } = STATUS_FILTERS[filters.status];
  const eventFiltersPending = !eventFiltersReady && (filters.mode !== "all" || eventAttention);
  const hasFilters = filters.search !== "" || filters.mode !== "all" || filters.status !== "all";
  const catalog = inView.map(adapter => {
    const sub = eventSubscriptions?.get(adapter.id);
    const mode: AdapterMode = sub || adapter.id === eventIntentAdapterId
      ? "event" : adapter.adapter_type === "webhook" ? "webhook" : adapter.run_mode;
    return { adapter, sub, mode, runtimeStatus: catalogRuntimeStatus(adapter) };
  });
  const visible = eventFiltersPending ? [] : catalog.filter(({ adapter, sub, mode, runtimeStatus }) =>
    (filters.mode === "all" || filters.mode === mode)
    && (runtime === "all" || runtime === runtimeStatus.dot)
    && (!eventAttention || (sub !== undefined && eventNeedsAttention(sub)))
    && (keyword === "" || [adapter.name, adapter.description].some(value => value.toLowerCase().includes(keyword))),
  );

  const batchEligible = visible.map(({ adapter }) => adapter).filter(adapter => adapterAccessLevel(adapter, accountPrincipal) !== "read"
    && !!adapter.batch_token && !(adapter.id === eventIntentAdapterId && !eventSubscriptions?.has(adapter.id)));
  const batchEligibleKey = batchEligible.map(adapter => adapter.id).join(",");
  const batchSelected = batchEligible.filter(adapter => batchSelection.includes(adapter.id));
  useEffect(() => {
    const ids = new Set(batchEligibleKey.split(",").filter(Boolean).map(Number));
    // Prune hidden/revoked targets; the click handler also uses the current visible intersection.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setBatchSelection(current => current.every(id => ids.has(id)) ? current : current.filter(id => ids.has(id)));
    setBatchLimitReached(false);
  }, [batchEligibleKey]);

  function changeBatchSelection(id: number, checked: boolean) {
    if (busy || batchBusy) return;
    setBatchLimitReached(false);
    if (checked && batchSelected.length >= ADAPTER_BATCH_LIMIT) {
      setBatchLimitReached(true);
      return;
    }
    setBatchSelection(checked ? [...batchSelected.map(adapter => adapter.id), id]
      : batchSelected.filter(adapter => adapter.id !== id).map(adapter => adapter.id));
  }

  function selectBatchVisible(checked: boolean) {
    if (batchEligible.length > ADAPTER_BATCH_LIMIT) {
      setBatchLimitReached(true);
      return;
    }
    setBatchLimitReached(false);
    setBatchSelection(checked ? batchEligible.map(adapter => adapter.id) : []);
  }

  function prepareBatch(action: AdapterBatchAction) {
    if (!onBatchPrepare || busy || batchBusy || batchSelected.length === 0 || batchSelected.length > ADAPTER_BATCH_LIMIT) return;
    void onBatchPrepare(action, batchSelected.map(adapter => ({ adapter_id: adapter.id, expected_token: adapter.batch_token! })));
  }
  const modeFilterOptions = (["all", "manual", "schedule", "event", "webhook"] as const)
    .filter(mode => mode !== "event" || eventSubscriptions !== undefined)
    .map(value => ({ value, label: t(`ux.filter.${value}`, { ns: "subscription" }) }));
  const statusFilterOptions = (Object.keys(STATUS_FILTERS) as AdapterStatusFilter[])
    .filter(value => !STATUS_FILTERS[value].eventAttention || eventSubscriptions !== undefined)
    .map(value => ({
      value,
      label: t(`catalog.statusFilter.${value}`),
      disabled: STATUS_FILTERS[value].eventAttention && !eventFiltersReady,
    }));

  return (
    <aside className="catalog" data-testid="adapter-catalog">
      <div className="catalog-header" data-testid="adapter-catalog-header">
        <div className="catalog-heading">
          <h2 className="catalog-title">{t("catalog.title")}</h2>
        </div>
        <div className="catalog-header-actions" data-testid="adapter-catalog-actions">
          <Button
            size="small"
            type="primary"
            data-testid="show-create-form"
            disabled={busy}
            onClick={() => {
              setCreating(true);
            }}
          >
            {t("catalog.new")}
          </Button>
          {onImport && (
            <Button size="small" autoInsertSpace={false} disabled={busy} onClick={onImport}>
              {t("import", { ns: "portable" })}
            </Button>
          )}
          <Tooltip title={t("catalog.refreshAria")}>
            <Button
              size="small"
              type="text"
              icon={<ReloadOutlined />}
              data-testid="refresh-adapters"
              aria-label={t("catalog.refreshAria")}
              loading={refreshing}
              disabled={busy}
              onClick={() => void handleRefresh()}
            />
          </Tooltip>
          <Popover
            title={t("catalog.helpTitle")}
            content={<span className="catalog-help-content">{t("catalog.helpDescription")}</span>}
            trigger="click"
          >
            <Button
              size="small"
              type="text"
              icon={<QuestionCircleOutlined />}
              data-testid="adapter-catalog-help"
              aria-label={t("catalog.helpAria")}
            />
          </Popover>
        </div>
      </div>

      <div
        className="catalog-toolbar"
        data-testid="adapter-catalog-toolbar"
        role="toolbar"
        aria-label={t("catalog.toolbarAria")}
      >
        <div className="catalog-search-control" aria-label={t("catalog.filterGroupAria")}>
          <Input
            className="catalog-search-input"
            data-testid="adapter-search"
            aria-label={t("catalog.search")}
            placeholder={t("catalog.search")}
            allowClear
            size="small"
            value={filters.search}
            onChange={(event) => setFilters((current) => ({ ...current, search: event.target.value }))}
          />
          <Select<AdapterMode | "all">
            size="small"
            data-testid="adapter-mode-filter"
            aria-label={t("ux.filterMode", { ns: "subscription" })}
            value={filters.mode}
            disabled={!eventFiltersReady}
            options={modeFilterOptions}
            onChange={(mode) => setFilters((current) => ({ ...current, mode }))}
          />
          <Select<AdapterStatusFilter>
            size="small"
            popupMatchSelectWidth={184}
            data-testid="adapter-status-filter"
            aria-label={t("catalog.filterStatusAria")}
            value={filters.status}
            options={statusFilterOptions}
            onChange={(value) => setFilters((current) => ({ ...current, status: value }))}
          />
        </div>
        <div className="catalog-meta">
          <span className="catalog-summary" data-testid="adapter-catalog-summary" role="status">
            {eventFiltersPending
              ? eventError ? t("catalog.resultsUnavailable") : t("ux.loading", { ns: "subscription" })
              : t("catalog.summary", { count: visible.length })}
          </span>
          {hasFilters && <Button size="small" type="link" onClick={() => setFilters(DEFAULT_FILTERS)}>
            {t("catalog.clearFilters")}
          </Button>}
          {onBatchPrepare && <Button size="small" type="link" className="catalog-batch-toggle"
            data-testid="batch-select-toggle" disabled={busy || batchBusy}
            onClick={() => { setBatchSelecting(!batchSelecting); setBatchSelection([]); setBatchLimitReached(false); }}>
            {t(batchSelecting ? "batch.exitSelection" : "batch.select")}
          </Button>}
        </div>
        {eventError && <Alert type="warning" showIcon message={t("ux.statusUnavailable", { ns: "subscription" })} />}
        {onBatchPrepare && (batchSelecting || hasBatchOperation) && <div className="catalog-batch" data-testid="catalog-batch">
          {hasBatchOperation && <Button size="small" type="link" onClick={onShowBatchOperation}>{t("batch.viewResult")}</Button>}
          {batchSelecting && <>
            <div className="catalog-batch-selection">
              <Checkbox aria-label={t("batch.selectVisible")} checked={batchEligible.length > 0 && batchSelected.length === batchEligible.length}
                indeterminate={batchSelected.length > 0 && batchSelected.length < batchEligible.length}
                disabled={busy || batchBusy || batchEligible.length === 0} onChange={event => selectBatchVisible(event.target.checked)}>
                {t("batch.selectVisible")}
              </Checkbox>
              <Button size="small" type="link" disabled={busy || batchBusy || batchSelected.length === 0}
                onClick={() => { setBatchSelection([]); setBatchLimitReached(false); }}>{t("batch.clear")}</Button>
            </div>
            <div className="catalog-batch-actions">
              <span aria-live="polite">{t("batch.selected", { count: batchSelected.length })}</span>
              <Button size="small" disabled={busy || batchBusy || batchSelected.length === 0} onClick={() => prepareBatch("start")}>{t("batch.start")}</Button>
              <Button size="small" disabled={busy || batchBusy || batchSelected.length === 0} onClick={() => prepareBatch("stop")}>{t("batch.stop")}</Button>
            </div>
            {batchLimitReached && <p className="catalog-batch-warning" role="alert">{t("batch.limit", { count: ADAPTER_BATCH_LIMIT })}</p>}
          </>}
        </div>}
      </div>

      <div className="catalog-list" data-testid="adapter-catalog-list">
        {eventFiltersPending ? null : visible.length === 0 ? (
          <Empty
            className="catalog-empty"
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={inView.length === 0 ? t("catalog.empty") : t("catalog.noMatch")}
          />
        ) : (
          visible.map(({ adapter, sub: eventSub, mode, runtimeStatus: runtimeStatusKey }) => {
            const accessLevel = adapterAccessLevel(adapter, accountPrincipal);
            const runtimeStatus = {
              ...runtimeStatusKey,
              label: t(`catalog.${runtimeStatusKey.label}`),
              fact: t(`catalog.${runtimeStatusKey.fact}`),
            };
            const statusDescription = t("catalog.statusDescription", {
              type: t(`types.${adapter.adapter_type}`),
              status: runtimeStatus.label,
            });
            const eventStatus = eventSub && eventStatusKey(eventSub);
            const eventAlert = eventSub !== undefined && eventNeedsAttention(eventSub);
            const eventStatusText = eventStatus
              ? eventAlert && ["receiving", "reconnecting", "starting"].includes(eventStatus)
                ? t("catalog.eventError")
                : t(`ux.status.${eventStatus}`, { ns: "subscription" })
              : null;
            const modeUnknown = eventSubscriptions !== undefined && !eventFiltersReady && mode === "manual";
            const modeLabel = modeUnknown ? t("ux.statusUnknown", { ns: "subscription" })
              : t(`ux.filter.${mode}`, { ns: "subscription" });
            const status = eventStatusText ?? (mode === "event" ? t("ux.notConfigured", { ns: "subscription" }) : runtimeStatus.label);
            const modeSummary = mode === "event" || modeUnknown
              ? `${LANGUAGE_LABELS[adapter.language]} · ${modeLabel} · ${status}` : undefined;
            const { warning, full: details } = catalogDetails(
              adapter, runtimeStatusKey, versionSeqById, workersById,
              (key, options) => t(key, options), modeSummary,
            );
            const statusLabel = eventAlert || !warning ? status : warning;
            const compactStatus = statusLabel === eventStatusText &&
              (eventStatus === "capacityPaused" || eventStatus === "connectionProblem" || eventStatus === "needsAttention")
              ? t(`catalog.eventStatus.${eventStatus}`) : statusLabel;
            const relationship = relationshipLabel(adapter, accountPrincipal, (key, options) =>
              t(key, options),
            );
            const ownerLabel = adapter.owner_user_id == null
              ? t("access.systemOwner")
              : adapter.owner_username ?? t("access.ownerUnknown");
            const accessibleDetails = modeSummary === undefined ? details.replace(runtimeStatus.fact, statusDescription) : details;
            const ariaLabel = adapter.access_level !== undefined || accountPrincipal !== undefined
              ? `${adapter.name}，${relationship}，${ownerLabel}，${accessibleDetails}`
              : `${adapter.name}，${accessibleDetails}`;
            return (
              <div key={adapter.id} className="catalog-row">
                {batchSelecting && onBatchPrepare && <Checkbox className="catalog-batch-checkbox"
                  aria-label={t("batch.selectAdapter", { name: adapter.name })}
                  title={accessLevel === "read" ? t("batch.readOnly") : !adapter.batch_token ? t("batch.refreshFirst")
                    : adapter.id === eventIntentAdapterId && !eventSub ? t("batch.configureFirst") : undefined}
                  checked={batchSelected.some(item => item.id === adapter.id)}
                  disabled={busy || batchBusy || !batchEligible.some(item => item.id === adapter.id)}
                  onChange={event => changeBatchSelection(adapter.id, event.target.checked)} />}
                <button
                  type="button"
                  data-testid="adapter-item"
                  className={adapter.id === selectedId ? "catalog-item selected" : "catalog-item"}
                  disabled={busy}
                  title={[adapter.name, relationship, ownerLabel, details].join(" · ")}
                  aria-label={ariaLabel}
                  onClick={() => onSelect(adapter)}
                >
                  <span className="catalog-item-heading">
                    <span className="catalog-item-name">{adapter.name}</span>
                    {(accessLevel === "edit" || accessLevel === "read") && (
                      <span className="catalog-item-access" data-testid="adapter-access" title={relationship}>
                        {t(accessLevel === "read" ? "catalog.readOnly" : "catalog.sharedEdit")}
                      </span>
                    )}
                  </span>
                  <span className="catalog-item-sub">
                    <span className="catalog-item-mode">{LANGUAGE_LABELS[adapter.language]} · {modeLabel}</span>
                    <span className={eventAlert || warning ? "catalog-item-status catalog-item-attention" : "catalog-item-status"}
                      title={statusLabel}>
                      {eventAlert || warning ? <ExclamationCircleOutlined /> : (
                        <span className={`catalog-status-dot catalog-status-${runtimeStatus.dot}`} />
                      )}
                      <span>{compactStatus}</span>
                    </span>
                  </span>
                </button>
                {/* M5.5.9：三点菜单按“复制/导出/保存为模板/设置”排列；点击菜单按钮不触发行选择，
                    再次点击或点击空白处由 Dropdown 关闭，键盘可达（原生 Button）。 */}
                <Dropdown
                  trigger={["click"]}
                  placement="bottomRight"
                  menu={{
                    items: [
                      ...(accessLevel === "read" ? [] : [{ key: "clone", label: t("catalog.clone") }]),
                      ...(onPortable && (accessLevel === "admin" || accessLevel === "owner") ? [
                        { key: "exportAdapter", label: t("exportAdapter", { ns: "portable" }) },
                        { key: "saveTemplate", label: t("saveTemplate", { ns: "portable" }) },
                      ] : []),
                      { key: "settings", label: t("catalog.settings") },
                    ],
                    onClick: ({ key }) => {
                      if (key === "exportAdapter" || key === "saveTemplate") {
                        onPortable?.(adapter, key);
                      } else if (key === "settings") {
                        onOpenSettings(adapter);
                      } else if (key === "clone") {
                        onClone(adapter);
                      }
                    },
                  }}
                >
                  <Button
                    size="small"
                    type="text"
                    className={adapter.id === selectedId
                      ? "catalog-item-menu catalog-item-menu-selected"
                      : "catalog-item-menu"}
                    disabled={busy}
                    aria-label={t("catalog.moreActions", { name: adapter.name })}
                    data-testid="adapter-item-menu"
                  >
                    ···
                  </Button>
                </Dropdown>
              </div>
            );
          })
        )}
      </div>

      <DrawerForm<CreateAdapterValues>
        form={createForm}
        title={t("catalog.createTitle")}
        width="min(560px, calc(100vw - 16px))"
        open={creating}
        formKey={creating ? "adapter-create" : "adapter-create-closed"}
        initialValues={{
          ...DEFAULT_CREATE_ADAPTER_VALUES,
        }}
        drawerProps={{
          destroyOnHidden: true,
          autoFocus: false,
          afterOpenChange: (open) => {
            if (open) createNameRef.current?.focus({ preventScroll: true });
            restoreFocus(open);
          },
          onKeyDown: handleCreateDialogKeyDown,
        }}
        onOpenChange={(open) => {
          if (!open) {
            createForm.resetFields();
          }
          createForm.setFieldsValue(DEFAULT_CREATE_ADAPTER_VALUES);
          setCreating(open);
        }}
        onFinish={(values) => handleCreate(values ?? createForm.getFieldsValue(true))}
        submitter={{
          render: (submitterProps) => [
            <Button
              key="submit"
              type="primary"
              data-testid="create-adapter"
              loading={submitting}
              disabled={busy}
              onClick={submitterProps.submit}
            >
              {t("catalog.create")}
            </Button>,
            <Button key="cancel" onClick={() => setCreating(false)}>
              {t("actions.cancel", { ns: "common" })}
            </Button>,
          ],
        }}
      >
        {onBrowseTemplates && <div className="ux-template-entry">
          <span>{t("catalog.templateHint")}</span>
          <Button disabled={busy} onClick={() => { if (onBrowseTemplates()) setCreating(false); }}>{t("catalog.fromTemplate")}</Button>
        </div>}
        <ProForm.Item
          name="name"
          label={t("catalog.name")}
          rules={[
            { required: true, whitespace: true, message: t("catalog.namePlaceholder") },
            { validator: (_: unknown, value: string) =>
              Array.from(value?.trim() ?? "").length <= 128
              ? Promise.resolve() : Promise.reject(new Error(t("settings.nameTooLong"))) },
          ]}
        >
          <Input
            ref={createNameRef}
            autoFocus
            data-testid="new-adapter-name"
            aria-label={t("catalog.name")}
            placeholder={t("catalog.namePlaceholder")}
            disabled={busy}
          />
        </ProForm.Item>
        <div role="radiogroup" aria-label={t("catalog.type")}>
          <ProForm.Item name="adapterType" label={t("catalog.type")}>
            <Radio.Group
              className="ux-create-types"
              data-testid="new-adapter-type"
              disabled={busy}
              options={[
                { value: "task", label: <span><strong>{t("catalog.manual")}</strong><small>{t("ux.createManual", { ns: "subscription" })}</small></span> },
                { value: "schedule", label: <span><strong>{t("catalog.schedule")}</strong><small>{t("ux.createSchedule", { ns: "subscription" })}</small></span> },
                { value: "webhook", label: <span><strong>{t("types.webhookAdapter")}</strong><small>{t("catalog.webhookHelp")}</small></span> },
                { value: "event", label: <span><strong>{t("ux.mode", { ns: "subscription" })}</strong><small>{t("ux.createEvent", { ns: "subscription" })}</small></span> },
              ]}
            />
          </ProForm.Item>
        </div>
        <div role="radiogroup" aria-label={t("catalog.language")}>
          <ProForm.Item name="language" label={t("catalog.languageField")}>
            <Radio.Group
              data-testid="new-adapter-language"
              optionType="button"
              buttonStyle="solid"
              disabled={busy}
              options={[
                { value: "python", label: "Python" },
                { value: "javascript", label: "JavaScript" },
                { value: "typescript", label: "TypeScript" },
                { value: "go", label: "Go" },
                { value: "java", label: "Java" },
              ]}
            />
          </ProForm.Item>
        </div>
        <ProForm.Item name="description" label={t("catalog.description")}>
          <Input.TextArea
            data-testid="new-adapter-description"
            aria-label={t("catalog.description")}
            placeholder={t("catalog.descriptionPlaceholder")}
            disabled={busy}
            rows={3}
          />
        </ProForm.Item>
        <p className="ux-muted">{createMode === "event" || createMode === "schedule"
          ? t(`ux.createNote.${createMode}`, { ns: "subscription" }) : t("catalog.createNote")}</p>
      </DrawerForm>
    </aside>
  );
}
