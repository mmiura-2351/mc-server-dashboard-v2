import { useQuery } from "@tanstack/react-query";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { useParams } from "react-router";
import {
  ApiError,
  api,
  isUploadAbortError,
  postFormWithProgress,
} from "../api/client.ts";
import { MAX_NAME_LENGTH, nameFits, serverNameBlank } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { FilePicker } from "../components/FilePicker.tsx";
import { MotdEditor } from "../components/MotdEditor.tsx";
import { CommunityPageTitle, PageTitle } from "../components/PageTitle.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { trackUpload } from "../components/useUploadProgress.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { MOTD_KEY } from "../motd.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import { PermissionsNotLoaded } from "../permissions/PermissionsNotLoaded.tsx";
import { usePermissions } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { MemoryLimitField, useMemoryLimit } from "./CreateMemoryLimitField.tsx";
import { ModpackForm } from "./ServerCreateModpack.tsx";
import {
  type ImportSource,
  incompleteServerId,
  serverCreateErrorPresentation,
  serverImportErrorPresentation,
  surfaceFieldValidationError,
} from "./serverCreateErrorPresentation.ts";
import { PLUGIN_UNSUPPORTED_TYPES, pluginTabLabelKey } from "./serverType.ts";
import { watchBody } from "./unanswered.ts";
import { handleTabKeyDown, panelId, tabId, useTabHash } from "./urlState.ts";
import { useCreateOutcome } from "./useCreateOutcome.ts";

// Server create wizard (WEBUI_SPEC.md 6.3). Two steps for a fresh server (type
// & version → config & EULA), an "Import ZIP" tab that uploads a prior export,
// or a server folder or world from elsewhere given its type and version, and a
// "Modpack" tab that creates one from a Modrinth modpack
// (ServerCreateModpack.tsx). The whole page is gated on `server:create`; the
// server stays authoritative (any 403/422/409 is surfaced honestly).

// The catalogued types `GET /versions` can resolve
// (vanilla/paper/fabric/forge/neoforge).
type CatalogType = "vanilla" | "paper" | "fabric" | "forge" | "neoforge";

const TYPE_LABEL: Record<string, TranslationKey> = {
  vanilla: "serverCreate.type.vanilla",
  paper: "serverCreate.type.paper",
  fabric: "serverCreate.type.fabric",
  forge: "serverCreate.type.forge",
  neoforge: "serverCreate.type.neoforge",
};
const TYPE_SUB: Record<string, TranslationKey> = {
  vanilla: "serverCreate.typeSub.vanilla",
  paper: "serverCreate.typeSub.paper",
  fabric: "serverCreate.typeSub.fabric",
  forge: "serverCreate.typeSub.forge",
  neoforge: "serverCreate.typeSub.neoforge",
};

// Per-server memory limit / CPU allocation in the create wizard, mirroring the
// Settings tab (ServerDetailPage.tsx). Both ride the `config` blob as reserved
// keys and are optional: a blank one is omitted.
const MEMORY_LIMIT_KEY = "memory_limit_mb";
const CPU_ALLOCATION_KEY = "cpu_millis";
const CPU_ALLOCATION_FLOOR_MILLIS = 100;
const CPU_ALLOCATION_CEILING_MILLIS = 128_000;

// A non-blank input is valid only as a whole number within range; blank is
// always allowed (the key is omitted, so the server gets the default share).
function cpuAllocationValid(value: string): boolean {
  if (value.trim() === "") {
    return true;
  }
  const parsed = Number(value);
  return (
    Number.isInteger(parsed) &&
    parsed >= CPU_ALLOCATION_FLOOR_MILLIS &&
    parsed <= CPU_ALLOCATION_CEILING_MILLIS
  );
}

// DNS-label regex for slug inline validation — mirrors the API rule.
const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

// A slug input is valid when it matches the DNS-label regex; blank is also
// allowed (leave field empty → auto-generate a random slug).
function slugCreateValid(value: string): boolean {
  return value.trim() === "" || SLUG_RE.test(value.trim());
}

export function ServerCreatePage() {
  // Create in the community named by the URL `:cid`, not the active one: the
  // two can disagree on a stale bookmark or a community the user has left, and
  // creating in the active community while the URL says another is wrong. The
  // active-community list is the caller's membership; the URL cid must be in
  // it. `ActiveCommunityProvider` adopts an in-membership cid as the active
  // community, so the `server:create` capability resolves for this cid.
  const { cid } = useParams();
  const { communities } = useActiveCommunity();
  const permissions = usePermissions();

  // Membership still loading: hold the chrome rather than flash a not-found.
  if (communities === undefined) {
    return (
      <Chrome>
        <PageTitle page={t("page.serverCreate")} />
        <p className="sub">{t("auth.loading")}</p>
      </Chrome>
    );
  }
  if (cid === undefined || !communities.some((c) => c.id === cid)) {
    return (
      <Chrome>
        <PageTitle page={t("community.notFound.title")} />
        <div className="empty">
          <div className="big">{t("community.notFound.title")}</div>
          <p className="sub">{t("community.notFound.body")}</p>
        </div>
      </Chrome>
    );
  }
  if (permissions.status !== "loaded") {
    return (
      <Chrome>
        <CommunityPageTitle communityId={cid} page={t("page.serverCreate")} />
        <PermissionsNotLoaded
          permissions={permissions}
          loading={t("auth.loading")}
        />
      </Chrome>
    );
  }
  if (!permissions.can("server:create")) {
    return (
      <Chrome>
        <CommunityPageTitle communityId={cid} page={t("page.serverCreate")} />
        <p className="field-error">{t("serverCreate.denied")}</p>
      </Chrome>
    );
  }
  // Keyed by the community, so what is typed, and a create still in flight,
  // belong to one community.
  return <Wizard key={cid} communityId={cid} />;
}

function Chrome({ children }: { children: React.ReactNode }) {
  return (
    <>
      <div className="page-head">
        <div>
          <h1>{t("page.serverCreate")}</h1>
          <div className="sub">{t("serverCreate.subtitle")}</div>
        </div>
      </div>
      {children}
    </>
  );
}

// The three modes live in the URL hash: the new-server wizard is the default
// and keeps a clean URL, while #import and #modpack deep-link to their tabs and
// Back walks the tab history. The wizard's internal steps stay in component
// state — they hold form input, so per-step history would make Back discard
// half-filled fields.
const TABS = ["new", "import", "modpack"] as const;

const TAB_LABEL: Record<(typeof TABS)[number], TranslationKey> = {
  new: "serverCreate.tab.new",
  import: "serverCreate.tab.import",
  modpack: "serverCreate.tab.modpack",
};

function Wizard({ communityId }: { communityId: string }) {
  const [tab, setTab] = useTabHash(TABS);
  return (
    <Chrome>
      <CommunityPageTitle
        communityId={communityId}
        page={t("page.serverCreate")}
        tab={tab === TABS[0] ? undefined : t(TAB_LABEL[tab])}
      />
      <div className="tabs" role="tablist">
        <button
          id={tabId("sc", "new")}
          type="button"
          role="tab"
          aria-selected={tab === "new"}
          aria-controls={panelId("sc", "new")}
          tabIndex={tab === "new" ? 0 : -1}
          className={`tab${tab === "new" ? " active" : ""}`}
          onClick={() => setTab("new")}
          onKeyDown={(e) => handleTabKeyDown(e, TABS, tab, setTab, "sc")}
        >
          {t("serverCreate.tab.new")}
        </button>
        <button
          id={tabId("sc", "import")}
          type="button"
          role="tab"
          aria-selected={tab === "import"}
          aria-controls={panelId("sc", "import")}
          tabIndex={tab === "import" ? 0 : -1}
          className={`tab${tab === "import" ? " active" : ""}`}
          onClick={() => setTab("import")}
          onKeyDown={(e) => handleTabKeyDown(e, TABS, tab, setTab, "sc")}
        >
          {t("serverCreate.tab.import")}
        </button>
        <button
          id={tabId("sc", "modpack")}
          type="button"
          role="tab"
          aria-selected={tab === "modpack"}
          aria-controls={panelId("sc", "modpack")}
          tabIndex={tab === "modpack" ? 0 : -1}
          className={`tab${tab === "modpack" ? " active" : ""}`}
          onClick={() => setTab("modpack")}
          onKeyDown={(e) => handleTabKeyDown(e, TABS, tab, setTab, "sc")}
        >
          {t("serverCreate.tab.modpack")}
        </button>
      </div>
      {tab === "new" ? (
        <div
          role="tabpanel"
          id={panelId("sc", "new")}
          aria-labelledby={tabId("sc", "new")}
        >
          <NewServerWizard communityId={communityId} />
        </div>
      ) : tab === "import" ? (
        <div
          role="tabpanel"
          id={panelId("sc", "import")}
          aria-labelledby={tabId("sc", "import")}
        >
          <ImportForm communityId={communityId} />
        </div>
      ) : (
        <div
          role="tabpanel"
          id={panelId("sc", "modpack")}
          aria-labelledby={tabId("sc", "modpack")}
        >
          <ModpackForm communityId={communityId} />
        </div>
      )}
    </Chrome>
  );
}

// The type and version a server is created as, or an archive from elsewhere is
// imported as: the catalog's types and the chosen type's versions, with the
// latest preselected unless `detectable`. Its state lives in the form that
// calls it, so the wizard keeps the choice while step 2 unmounts the picker.
// `enabled` holds the catalog read back until the picker is shown. With
// `detectable`, no type (`null`) and no version (`""`) stand for "detect it
// from the archive", and are where the choice starts.
function useTypeVersionChoice(enabled = true, detectable = false) {
  const [type, setType] = useState<CatalogType | null>(null);
  const [pickedVersion, setVersion] = useState("");

  const typesQuery = useQuery({
    queryKey: ["versions"],
    queryFn: ({ signal }) => api.get("/api/versions", { signal }),
    enabled,
  });

  const versionsQuery = useQuery({
    queryKey: ["versions", type],
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/versions/{server_type}", { server_type: type as string }),
        { signal },
      ),
    enabled: type !== null,
  });
  const versions = versionsQuery.data?.versions ?? [];

  // The version the select shows: the pick while the list holds it, else the
  // select's first option, which is the latest version (catalogs list newest
  // first) unless the version can be detected.
  const version = versions.includes(pickedVersion)
    ? pickedVersion
    : detectable
      ? ""
      : (versions[0] ?? "");

  return {
    type,
    version,
    setVersion,
    detectable,
    chooseType: (next: CatalogType | null) => {
      if (next === type) {
        return;
      }
      setType(next);
      setVersion("");
    },
    typesState: classifyQueryResult(typesQuery),
    catalogTypes: typesQuery.data?.server_types ?? [],
    versionsState: classifyQueryResult(versionsQuery),
    versions,
  };
}

type TypeVersionChoice = ReturnType<typeof useTypeVersionChoice>;

function TypeVersionPicker({
  choice,
  versionSelectId,
}: {
  choice: TypeVersionChoice;
  versionSelectId: string;
}) {
  const {
    type,
    version,
    setVersion,
    detectable,
    chooseType,
    typesState,
    catalogTypes,
    versionsState,
    versions,
  } = choice;
  return typesState.kind === "pending" ? (
    <p className="sub">{t("serverCreate.typeLoading")}</p>
  ) : /* Error only when there is nothing to show (initial load
       failed). A failed background refetch retains `data`, so
       the cached types keep rendering through transient API
       blips. */
  typesState.kind === "error" ? (
    <p className="field-error">{t("serverCreate.typeLoadError")}</p>
  ) : (
    <>
      <div className="type-cards">
        {detectable && (
          <button
            type="button"
            className={`type-card${type === null ? " selected" : ""}`}
            aria-pressed={type === null}
            onClick={() => chooseType(null)}
          >
            <div className="t-name">{t("serverCreate.import.detect")}</div>
            <div className="t-sub">{t("serverCreate.import.detectSub")}</div>
          </button>
        )}
        {catalogTypes.map((typeOption) => (
          <button
            key={typeOption}
            type="button"
            className={`type-card${type === typeOption ? " selected" : ""}`}
            aria-pressed={type === typeOption}
            onClick={() => chooseType(typeOption as CatalogType)}
          >
            <div className="t-name">
              {TYPE_LABEL[typeOption] !== undefined
                ? t(TYPE_LABEL[typeOption])
                : typeOption}
            </div>
            <div className="t-sub">
              {TYPE_SUB[typeOption] !== undefined
                ? t(TYPE_SUB[typeOption])
                : ""}
            </div>
          </button>
        ))}
      </div>
      {type !== null && (
        <div className="field">
          <label htmlFor={versionSelectId}>
            {t("serverCreate.versionLabel")}
          </label>
          {versionsState.kind === "pending" ? (
            <p className="sub">{t("serverCreate.versionLoading")}</p>
          ) : /* Error only when there is nothing to show
               (initial load failed). A failed background
               refetch retains `data`, so the cached versions
               keep rendering through transient blips. */
          versionsState.kind === "error" ? (
            <p className="field-error">{t("serverCreate.versionLoadError")}</p>
          ) : (
            <select
              id={versionSelectId}
              value={version}
              onChange={(e) => setVersion(e.target.value)}
            >
              {detectable && (
                <option value="">{t("serverCreate.import.detect")}</option>
              )}
              {versions.map((v) => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
    </>
  );
}

interface PropOverride {
  key: string;
  value: string;
}

function NewServerWizard({ communityId }: { communityId: string }) {
  const { openServer, openCreated, fieldError } = useCreateOutcome(communityId);
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();

  const [step, setStep] = useState(1);
  const choice = useTypeVersionChoice();
  const { type, version } = choice;
  // The version step 1 showed on Next. Step 2 does not show it, so a version
  // list read again there does not change what Create sends.
  const [confirmedVersion, setConfirmedVersion] = useState("");
  const [port, setPort] = useState("");
  // Once the user edits the port, the auto-suggest must never overwrite it.
  const [portTouched, setPortTouched] = useState(false);
  const [name, setName] = useState("");
  // Optional join address name (slug). Blank = auto-generate.
  const [slug, setSlug] = useState("");
  const [props, setProps] = useState<PropOverride[]>([]);
  // An empty string is unset (the key is omitted); a number is the value in MiB
  // / millicores.
  const memoryLimit = useMemoryLimit();
  const [cpuAllocation, setCpuAllocation] = useState("");
  const [acceptEula, setAcceptEula] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [nameError, setNameError] = useState<string | undefined>();
  const [slugError, setSlugError] = useState<string | undefined>();
  const [portError, setPortError] = useState<string | undefined>();

  // In relay mode the game port is hidden and API-managed: players join
  // port-less via the slug hostname, so the create form surfaces no port
  // control. In direct mode the port stays user-editable.
  const metaQuery = useQuery({
    queryKey: ["meta"],
    queryFn: ({ signal }) => api.get("/api/meta", { signal }),
  });
  // While loading or on error, default to showing the port control (treat as
  // direct-mode): hiding port controls on error is more disruptive than briefly
  // showing them.
  const relayEnabled =
    metaQuery.isLoading || metaQuery.isError
      ? false
      : metaQuery.data?.relay_enabled === true;

  const portCheck = usePortCheck(port);

  // On reaching the config step, prefill the game port from the next free port
  // (GET /ports/available, SPEC 6.3) unless the user has already typed one. A
  // failed suggest leaves the field empty — the user can still type a port.
  useEffect(() => {
    if (step !== 2 || portTouched || relayEnabled) {
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const result = await api.get("/api/ports/available");
        const next = result.ports?.[0];
        if (!cancelled && !portTouched && typeof next === "number") {
          setPort(String(next));
        }
      } catch {
        // Leave the field empty; the user types a port and the on-blur check
        // still validates it.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [step, portTouched, relayEnabled]);

  const cpuAllocationOk = cpuAllocationValid(cpuAllocation);
  const slugOk = slugCreateValid(slug);
  const nameOk = nameFits(name);

  async function onCreate() {
    setSubmitting(true);
    setNameError(undefined);
    setSlugError(undefined);
    setPortError(undefined);
    const config: Record<string, string | number> = {};
    for (const { key, value } of props) {
      if (key.trim() !== "") {
        config[key.trim()] = value;
      }
    }
    // Layer the resource fields: a number when set, omitted when blank. The API
    // then applies the operator's default memory limit, if one is set, and the
    // server runs with the default CPU share.
    if (memoryLimit.value.trim() !== "") {
      config[MEMORY_LIMIT_KEY] = Number(memoryLimit.value);
    }
    if (cpuAllocation.trim() !== "") {
      config[CPU_ALLOCATION_KEY] = Number(cpuAllocation);
    }
    try {
      const server = await api.post(
        apiPath("/api/communities/{community_id}/servers", {
          community_id: communityId,
        }),
        {
          body: JSON.stringify({
            name,
            mc_edition: "java",
            mc_version: confirmedVersion,
            server_type: type,
            config,
            accept_eula: acceptEula,
            // In relay mode the port is hidden and API-allocated, so omit it;
            // in direct mode send the chosen port (null = auto-assign).
            ...(relayEnabled
              ? {}
              : { game_port: port === "" ? null : Number(port) }),
            // Blank slug = omit so the API auto-generates a random one.
            ...(slug.trim() !== "" ? { slug: slug.trim() } : {}),
          }),
        },
      );
      openCreated(server.id, name);
    } catch (err) {
      if (onForbidden(err)) {
        setSubmitting(false);
        return;
      }
      handleCreateError(
        err,
        showToast,
        fieldError(setNameError),
        fieldError(setSlugError),
        fieldError(setPortError),
      );
      const created = incompleteServerId(err);
      if (created !== undefined) {
        openServer(created);
        return;
      }
      setSubmitting(false);
    }
  }

  return (
    <>
      <StepRail step={step} />

      {step === 1 && (
        <div className="card">
          <h2>{t("serverCreate.typeHeading")}</h2>
          <TypeVersionPicker choice={choice} versionSelectId="version-select" />
          <div className="wizard-foot">
            <button
              type="button"
              className="btn primary"
              disabled={type === null || version === ""}
              onClick={() => {
                setConfirmedVersion(version);
                setStep(2);
              }}
            >
              {t("serverCreate.next")}
            </button>
          </div>
        </div>
      )}

      {step === 2 && (
        <div className="card">
          <div className="field">
            <label htmlFor="name-input">{t("serverCreate.nameLabel")}</label>
            <input
              id="name-input"
              type="text"
              aria-required
              {...fieldErrorProps(
                (!nameOk || nameError !== undefined) && "name-input-error",
              )}
              value={name}
              placeholder={t("serverCreate.namePlaceholder")}
              onChange={(e) => setName(e.target.value)}
            />
            {!nameOk ? (
              <FieldError id="name-input-error" as="div" className="error">
                {t("serverCreate.nameTooLong", {
                  max: MAX_NAME_LENGTH,
                })}
              </FieldError>
            ) : (
              nameError !== undefined && (
                <FieldError id="name-input-error" as="div" className="error">
                  {nameError}
                </FieldError>
              )
            )}
          </div>

          {relayEnabled ? null : (
            <div className="field">
              <label htmlFor="port-input">{t("serverCreate.portLabel")}</label>
              <input
                id="port-input"
                type="number"
                {...fieldErrorProps(
                  (portError !== undefined || portCheck.refused) &&
                    "port-input-error",
                )}
                value={port}
                onChange={(e) => {
                  setPortTouched(true);
                  setPort(e.target.value);
                  setPortError(undefined);
                }}
                onBlur={() => portCheck.check()}
              />
              {portError !== undefined ? (
                <FieldError id="port-input-error" as="div" className="error">
                  {portError}
                </FieldError>
              ) : (
                <PortFeedback id="port-input-error" state={portCheck.state} />
              )}
            </div>
          )}

          {relayEnabled && (
            <div className="field">
              <label htmlFor="slug-input">{t("serverCreate.slugLabel")}</label>
              <input
                id="slug-input"
                type="text"
                {...fieldErrorProps(
                  (slugError !== undefined || !slugOk) && "slug-input-error",
                )}
                value={slug}
                placeholder={t("serverCreate.slugPlaceholder")}
                onChange={(e) => {
                  setSlug(e.target.value);
                  setSlugError(undefined);
                }}
              />
              {slugError !== undefined ? (
                <FieldError id="slug-input-error" as="div" className="error">
                  {slugError}
                </FieldError>
              ) : !slugOk ? (
                <FieldError id="slug-input-error" as="div" className="error">
                  {t("serverCreate.slugInvalid")}
                </FieldError>
              ) : (
                <div className="hint">{t("serverCreate.slugHint")}</div>
              )}
            </div>
          )}

          <MemoryLimitField id="memory-limit-input" limit={memoryLimit} />

          <div className="field">
            <label htmlFor="cpu-allocation-input">
              {t("serverCreate.cpuAllocationLabel")}
            </label>
            <input
              id="cpu-allocation-input"
              type="number"
              {...fieldErrorProps(
                !cpuAllocationOk && "cpu-allocation-input-error",
              )}
              value={cpuAllocation}
              placeholder={t("serverCreate.cpuAllocationDefault")}
              onChange={(e) => setCpuAllocation(e.target.value)}
            />
            {cpuAllocationOk ? (
              <div className="hint">{t("serverCreate.cpuAllocationHint")}</div>
            ) : (
              <FieldError
                id="cpu-allocation-input-error"
                as="div"
                className="error"
              >
                {t("serverCreate.cpuAllocationRange")}
              </FieldError>
            )}
          </div>

          <PropsEditor props={props} serverName={name} onChange={setProps} />

          <div className="field">
            <label className="checkbox">
              <input
                type="checkbox"
                checked={acceptEula}
                onChange={(e) => setAcceptEula(e.target.checked)}
              />
              {t("serverCreate.eulaLabel")}
            </label>
            {!acceptEula && (
              <div className="hint warn" role="status">
                {t("serverCreate.eulaWarning")}
              </div>
            )}
          </div>

          <div className="wizard-foot">
            <button
              type="button"
              className="btn ghost"
              onClick={() => setStep(1)}
            >
              {t("serverCreate.back")}
            </button>
            <ActionButton
              type="button"
              className="btn primary"
              disabled={
                submitting ||
                serverNameBlank(name) ||
                !nameOk ||
                !memoryLimit.ok ||
                !cpuAllocationOk ||
                !slugOk
              }
              onClick={onCreate}
            >
              {submitting
                ? t("serverCreate.creating")
                : t("serverCreate.create")}
            </ActionButton>
          </div>
        </div>
      )}
    </>
  );
}

function StepRail({ step }: { step: number }) {
  const steps: TranslationKey[] = [
    "serverCreate.step.type",
    "serverCreate.step.config",
  ];
  return (
    <div className="wizard-steps">
      {steps.map((key, i) => {
        const n = i + 1;
        const cls = n === step ? "active" : n < step ? "done" : "";
        return (
          <div key={key} className={`step ${cls}`.trim()}>
            {n} · {t(key)}
          </div>
        );
      })}
    </div>
  );
}

function PropsEditor({
  props,
  serverName,
  onChange,
}: {
  props: PropOverride[];
  serverName: string;
  onChange: (next: PropOverride[]) => void;
}) {
  return (
    <div className="field">
      {/* A group heading for the override rows, not a control label. */}
      <span className="group-label">{t("serverCreate.propsHeading")}</span>
      <div className="hint">{t("serverCreate.propsHint")}</div>
      {props.map((row, i) => {
        const setValue = (value: string) =>
          onChange(props.map((p, j) => (j === i ? { ...p, value } : p)));
        // The `motd` row edits its value in the MOTD editor.
        const motd = row.key.trim() === MOTD_KEY;
        return (
          // The list is positional and user-built; the index is a stable enough key.
          // biome-ignore lint/suspicious/noArrayIndexKey: positional override rows
          <div key={i} className={motd ? "prop-row motd-row" : "prop-row"}>
            <input
              type="text"
              aria-label={t("serverCreate.propKeyPlaceholder")}
              placeholder={t("serverCreate.propKeyPlaceholder")}
              value={row.key}
              onChange={(e) =>
                onChange(
                  props.map((p, j) =>
                    j === i ? { ...p, key: e.target.value } : p,
                  ),
                )
              }
            />
            {!motd && (
              <input
                type="text"
                aria-label={t("serverCreate.propValuePlaceholder")}
                placeholder={t("serverCreate.propValuePlaceholder")}
                value={row.value}
                onChange={(e) => setValue(e.target.value)}
              />
            )}
            <button
              type="button"
              className="btn sm ghost"
              onClick={() => onChange(props.filter((_, j) => j !== i))}
            >
              {t("serverCreate.propRemove")}
            </button>
            {motd && (
              <MotdEditor
                value={row.value}
                serverName={serverName}
                onChange={setValue}
              />
            )}
          </div>
        );
      })}
      <button
        type="button"
        className="btn sm"
        onClick={() => onChange([...props, { key: "", value: "" }])}
      >
        {t("serverCreate.propAdd")}
      </button>
      {!props.some((row) => row.key.trim() === MOTD_KEY) && (
        <button
          type="button"
          className="btn sm"
          onClick={() => onChange([...props, { key: MOTD_KEY, value: "" }])}
        >
          {t("motd.add")}
        </button>
      )}
    </div>
  );
}

type PortState =
  | { kind: "idle" }
  | { kind: "checking" }
  | { kind: "available" }
  | { kind: "taken" }
  | { kind: "out_of_range" }
  | { kind: "error" };

function usePortCheck(port: string) {
  const [state, setState] = useState<PortState>({ kind: "idle" });
  // Only the latest issued check may apply its result: blurs on different ports
  // can resolve out of order and a stale response must not clobber the current
  // verdict.
  const latestRequest = useRef(0);

  async function check() {
    if (port === "") {
      latestRequest.current += 1;
      setState({ kind: "idle" });
      return;
    }
    const requestId = ++latestRequest.current;
    setState({ kind: "checking" });
    try {
      const result = await api.get(
        apiPath("/api/ports/check/{port}", { port }),
      );
      if (latestRequest.current !== requestId) return;
      if (result.in_range === false) {
        setState({ kind: "out_of_range" });
      } else if (result.available === true) {
        setState({ kind: "available" });
      } else {
        setState({ kind: "taken" });
      }
    } catch {
      if (latestRequest.current !== requestId) return;
      setState({ kind: "error" });
    }
  }

  return {
    state,
    // A check that failed says nothing about the port.
    refused: state.kind === "taken" || state.kind === "out_of_range",
    check,
  };
}

function PortFeedback({ id, state }: { id: string; state: PortState }) {
  if (state.kind === "idle") {
    return <div className="hint">{t("serverCreate.portHint")}</div>;
  }
  if (state.kind === "checking") {
    return <div className="hint">{t("serverCreate.portChecking")}</div>;
  }
  if (state.kind === "available") {
    return (
      <div className="hint ok" role="status">
        {t("serverCreate.portAvailable")}
      </div>
    );
  }
  const key: TranslationKey =
    state.kind === "taken"
      ? "serverCreate.portTaken"
      : state.kind === "out_of_range"
        ? "serverCreate.portOutOfRange"
        : "serverCreate.portCheckFailed";
  return (
    <FieldError id={id} as="div" className="error">
      {t(key)}
    </FieldError>
  );
}

// What the Import ZIP tab says of each source: a lead under the source choice,
// at most three facts listed under it, and the hint under the file picker. The
// rest sits under the field it concerns (WEBUI_SPEC.md 6.3). An archive from
// elsewhere's last fact, on its jars, follows the type picked
// (`jarsListedText`).
const IMPORT_TEXT: Record<
  ImportSource,
  { lead: TranslationKey; facts: TranslationKey[]; fileHint: TranslationKey }
> = {
  export: {
    lead: "serverCreate.import.lead",
    facts: [
      "serverCreate.import.schedulesOff",
      "serverCreate.import.settingDefault",
    ],
    fileHint: "serverCreate.import.fileHint",
  },
  elsewhere: {
    lead: "serverCreate.import.leadElsewhere",
    facts: [
      "serverCreate.import.worldFolder",
      "serverCreate.import.filesCarryOver",
    ],
    fileHint: "serverCreate.import.fileHintElsewhere",
  },
};

// Where an archive from elsewhere's jars are listed: the content tab the server
// page shows for the type picked, either tab while the type is left to detect,
// and nothing for a type whose page has no such tab.
function jarsListedText(type: CatalogType | null): string | undefined {
  if (type === null) {
    return t("serverCreate.import.pluginsListedEither", {
      mods: t("serverDetail.tab.mods"),
      plugins: t("serverDetail.tab.plugins"),
    });
  }
  if (PLUGIN_UNSUPPORTED_TYPES.has(type)) {
    return undefined;
  }
  return t("serverCreate.import.pluginsListed", {
    tab: t(pluginTabLabelKey(type)),
  });
}

function ImportForm({ communityId }: { communityId: string }) {
  const { openServer, openCreated, fieldError } = useCreateOutcome(communityId);
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const [name, setName] = useState("");
  const [source, setSource] = useState<ImportSource>("export");
  const choice = useTypeVersionChoice(source === "elsewhere", true);
  const [file, setFile] = useState<File | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [nameError, setNameError] = useState<string | undefined>();
  const nameOk = nameFits(name);
  const jarsListed =
    source === "elsewhere" ? jarsListedText(choice.type) : undefined;

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (file === null) {
      showToast(t("serverCreate.import.noFile"), "error");
      return;
    }
    setSubmitting(true);
    setNameError(undefined);
    const form = new FormData();
    form.append("file", file);
    form.append("name", name);
    // An export sends neither field: the API refuses them beside its
    // descriptor (`descriptor_present`). Neither is a field left to detect:
    // the API detects it from the archive.
    if (source === "elsewhere") {
      if (choice.type !== null) {
        form.append("server_type", choice.type);
      }
      if (choice.version !== "") {
        form.append("mc_version", choice.version);
      }
    }
    const archiveBody = watchBody(file.size);
    try {
      const server = await trackUpload(file, (onProgress, signal) =>
        postFormWithProgress(
          apiPath("/api/communities/{community_id}/servers/import", {
            community_id: communityId,
          }),
          form,
          archiveBody.watch(onProgress),
          signal,
        ),
      );
      openCreated(server.id, name);
    } catch (err) {
      if (isUploadAbortError(err)) {
        setSubmitting(false);
        return;
      }
      if (onForbidden(err)) {
        setSubmitting(false);
        return;
      }
      handleImportError(
        err,
        showToast,
        fieldError(setNameError),
        archiveBody.sent,
        source,
      );
      const created = incompleteServerId(err);
      if (created !== undefined) {
        openServer(created);
        return;
      }
      setSubmitting(false);
    }
  }

  return (
    <form className="card" onSubmit={onSubmit}>
      <h2>{t("serverCreate.import.heading")}</h2>
      <fieldset className="field">
        <legend>{t("serverCreate.import.sourceLabel")}</legend>
        <label>
          <input
            type="radio"
            name="import-source"
            checked={source === "export"}
            onChange={() => setSource("export")}
          />
          {t("serverCreate.import.sourceExport")}
        </label>
        <label>
          <input
            type="radio"
            name="import-source"
            checked={source === "elsewhere"}
            onChange={() => setSource("elsewhere")}
          />
          {t("serverCreate.import.sourceElsewhere")}
        </label>
      </fieldset>
      <p>{t(IMPORT_TEXT[source].lead)}</p>
      <ul>
        {IMPORT_TEXT[source].facts.map((fact) => (
          <li key={fact}>{t(fact)}</li>
        ))}
        {jarsListed !== undefined && <li>{jarsListed}</li>}
      </ul>
      {source === "elsewhere" && (
        <>
          <TypeVersionPicker
            choice={choice}
            versionSelectId="import-version-select"
          />
          <div className="field">
            <div className="hint">{t("serverCreate.import.detectHint")}</div>
          </div>
        </>
      )}
      <div className="field">
        <label htmlFor="import-name">{t("serverCreate.nameLabel")}</label>
        <input
          id="import-name"
          type="text"
          value={name}
          placeholder={t("serverCreate.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
          required
          {...fieldErrorProps(
            (!nameOk || nameError !== undefined) && "import-name-error",
          )}
        />
        {!nameOk ? (
          <FieldError id="import-name-error" as="div" className="error">
            {t("serverCreate.nameTooLong", { max: MAX_NAME_LENGTH })}
          </FieldError>
        ) : nameError !== undefined ? (
          <FieldError id="import-name-error" as="div" className="error">
            {nameError}
          </FieldError>
        ) : (
          source === "export" && (
            <div className="hint">{t("serverCreate.import.nameHint")}</div>
          )
        )}
      </div>
      <div className="field">
        <label htmlFor="import-file">
          {t("serverCreate.import.fileLabel")}
        </label>
        <FilePicker
          id="import-file"
          accept=".zip"
          file={file}
          onSelect={setFile}
        />
        <div className="hint">{t(IMPORT_TEXT[source].fileHint)}</div>
      </div>
      <UploadProgressList />
      <div className="wizard-foot">
        <ActionButton
          type="submit"
          className="btn primary"
          disabled={submitting || serverNameBlank(name) || !nameOk}
        >
          {submitting
            ? t("serverCreate.import.importing")
            : t("serverCreate.import.submit")}
        </ActionButton>
      </div>
    </form>
  );
}

// Surface a create failure: a structural validation error inline on the name or
// port field, anything else where the presentation contract places it
// (serverCreateErrorPresentation.ts), inline on the name or slug field, or as a
// toast.
function handleCreateError(
  err: unknown,
  showToast: (m: string, k: "error") => void,
  setNameError: (m: string) => void,
  setSlugError: (m: string) => void,
  setPortError: (m: string) => void,
): void {
  if (surfaceFieldValidationError(err, setNameError, setPortError)) {
    return;
  }
  const { target, key, params } = serverCreateErrorPresentation(
    err instanceof ApiError ? err.reason : undefined,
    err instanceof ApiError ? err.body : undefined,
  );
  if (target === "name") {
    setNameError(t(key));
  } else if (target === "slug") {
    setSlugError(t(key));
  } else {
    showToast(t(key, params), "error");
  }
}

// Import-specific surfacing: a bad archive / oversize upload, plus the create
// reasons it shares (name conflict, …). The import form has no slug field, so
// its presentation only ever targets the name field or a toast.
function handleImportError(
  err: unknown,
  showToast: (m: string, k: "error") => void,
  setNameError: (m: string) => void,
  bodySent: boolean,
  source: ImportSource,
): void {
  if (surfaceFieldValidationError(err, setNameError)) {
    return;
  }
  const problem = err instanceof ApiError ? err : undefined;
  const { target, key } = serverImportErrorPresentation(
    problem?.status,
    problem?.reason,
    problem?.body,
    bodySent,
    source,
  );
  if (target === "name") {
    setNameError(t(key));
  } else {
    showToast(t(key), "error");
  }
}
