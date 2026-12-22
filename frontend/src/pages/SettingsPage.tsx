import { Database, Lock, Users } from "lucide-react";
import React, { useEffect, useState } from "react";
import type { components } from "../api/schema";
import { SettingsFamilyTab } from "../components/settings/SettingsFamilyTab";
import { SettingsSecurityTab } from "../components/settings/SettingsSecurityTab";
import { SettingsSystemTab } from "../components/settings/SettingsSystemTab";

type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type SessionDto = components["schemas"]["SessionDto"];
type PanDto = components["schemas"]["PanDto"];
type AccountDto = components["schemas"]["AccountDto"];
type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];

export interface SettingsPageProps {
  summary: SettingsSummaryResponse | null;
  sessions: SessionDto[];
  secretNames: string[];
  pans: PanDto[];
  accounts: AccountDto[];
  /** Privacy mode: PANs stay masked and cannot be revealed. */
  privacy: boolean;
  dataMode?: "real" | "sample";
  /** Open a specific tab when arriving from a Quality fix link. */
  initialSubTab?: "family" | "system" | "security";
  /** Scroll to and focus one account's link choice when arriving from Quality. */
  initialAccountId?: number | null;
  /** Focus the fund folio selector for this mutual fund when arriving from Quality. */
  initialInstrumentId?: number | null;
  onUpdatePreferences: (
    prefs: Record<string, string>,
    confirmBackupSecondDir?: boolean
  ) => Promise<PreferencesUpdateResponse>;
  /** `expiresInDays` null = never expires; `panIds` null = every PAN. */
  onUpsertPan: (pan: string, label: string, isPrimary: boolean) => Promise<void>;
  onReassignAccountPan: (accountId: number, ownerPan: string) => Promise<void>;
  onSetAccountLink: (
    accountId: number,
    dematAccountId: number | "outside" | null,
    targetKind?: "demat" | "folio" | "separate",
    instrumentId?: number | null
  ) => Promise<void>;
  /** Resolves to how many other sessions were signed out with the passkey. */
  onSignOutSession: (id: number) => Promise<void>;
  /** Resolves to how many sessions were signed out. */
  onSignOutOtherSessions: () => Promise<number>;
  onSaveSecret: (name: string, value: string) => Promise<void>;
  onDeleteSecret: (name: string) => Promise<void>;
  onUpdateSchedule: (jobName: string, enabled: boolean, cron: string) => Promise<void>;
  onRunJob: (jobName: string) => Promise<void>;
  onRestoreIgnoredInstrument: (instrumentId: number) => Promise<void>;
  onRunBackup: () => Promise<void>;
  onResetNotes: () => Promise<void>;
  onRefresh: () => Promise<void>;
}

export const SettingsPage: React.FC<SettingsPageProps> = ({
  privacy,
  dataMode = "real",
  initialSubTab,
  initialAccountId,
  initialInstrumentId,
  summary,
  sessions,
  secretNames,
  pans,
  accounts,
  onUpdatePreferences,
  onUpsertPan,
  onReassignAccountPan,
  onSetAccountLink,
  onSignOutSession,
  onSignOutOtherSessions,
  onSaveSecret,
  onDeleteSecret,
  onUpdateSchedule,
  onRunJob,
  onRestoreIgnoredInstrument,
  onRunBackup,
  onResetNotes,
  onRefresh,
}) => {
  const [subTab, setSubTab] = useState<"family" | "system" | "security">(
    initialSubTab ?? "family"
  );
  const [confirmSignOutOthers, setConfirmSignOutOthers] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  // Confirmations
  const [confirmSecretName, setConfirmSecretName] = useState<string | null>(null);

  // Family PAN form
  const [panForm, setPanForm] = useState({ pan: "", label: "", isPrimary: false });
  const [acctPanDraft, setAcctPanDraft] = useState<Record<number, string>>({});

  // Security / Secret form
  const [secretName, setSecretName] = useState("cas_password_primary");
  const [secretVal, setSecretVal] = useState("");

  // System preferences & scheduler draft
  const [prefDraft, setPrefDraft] = useState<Record<string, string>>({});
  const [cronDraft, setCronDraft] = useState<Record<string, string>>({});
  const [schedBusyJob, setSchedBusyJob] = useState<string | null>(null);

  useEffect(() => {
    if (initialSubTab) setSubTab(initialSubTab);
  }, [initialSubTab]);

  useEffect(() => {
    if (summary?.preferences) {
      setPrefDraft(summary.preferences);
    }
    if (summary?.scheduled_jobs) {
      const nextCron: Record<string, string> = {};
      for (const j of summary.scheduled_jobs) {
        nextCron[j.job_name] = j.cron;
      }
      setCronDraft(nextCron);
    }
  }, [summary]);


  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-[20px] font-semibold tracking-tight">Settings</h1>
          <p className="text-[13px] text-[var(--cv-ink-muted)]">
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-1 border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-1 shadow-[var(--cv-shadow-card)]">
          {(
            [
              ["family", "Family & PANs", Users],
              ["system", "Sync & Backups", Database],
              ["security", "Security & Secrets", Lock],
            ] as const
          ).map(([id, lbl, Icon]) => (
            <button
              key={id}
              type="button"
              onClick={() => {
                setSubTab(id);
                setErrMsg(null);
                setStatusMsg(null);
                setConfirmSecretName(null);
              }}
              className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-[2px] text-[13px] transition-colors ${
                subTab === id
                  ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                  : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              <span>{lbl}</span>
            </button>
          ))}
        </div>
      </div>

      {dataMode === "sample" && (
        <div className="rounded-[2px] border border-[var(--cv-gold)]/50 bg-[var(--cv-gold-soft)] px-3 py-2 text-[12px] text-[var(--cv-ink-muted)] leading-relaxed">
          You are viewing sample data settings. Family members, preferences, secrets and backups on
        </div>
      )}

      {statusMsg && (
        <div className="p-2.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px] font-semibold">
          {statusMsg}
        </div>
      )}
      {errMsg && (
        <div className="p-2.5 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[13px]">
          {errMsg}
        </div>
      )}

      {subTab === "family" && (
        <SettingsFamilyTab
          pans={pans}
          accounts={accounts}
          focusAccountId={initialAccountId}
          focusInstrumentId={initialInstrumentId}
          privacy={privacy}
          panForm={panForm}
          setPanForm={setPanForm}
          acctPanDraft={acctPanDraft}
          setAcctPanDraft={setAcctPanDraft}
          onUpsertPan={onUpsertPan}
          onReassignAccountPan={onReassignAccountPan}
          onSetAccountLink={onSetAccountLink}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "system" && (
        <SettingsSystemTab
          summary={summary}
          sampleMode={dataMode === "sample"}
          prefDraft={prefDraft}
          setPrefDraft={setPrefDraft}
          cronDraft={cronDraft}
          setCronDraft={setCronDraft}
          schedBusyJob={schedBusyJob}
          setSchedBusyJob={setSchedBusyJob}
          onUpdatePreferences={onUpdatePreferences}
          onUpdateSchedule={onUpdateSchedule}
          onRunJob={onRunJob}
          onRestoreIgnoredInstrument={onRestoreIgnoredInstrument}
          onRunBackup={onRunBackup}
          onResetNotes={onResetNotes}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "security" && (
        <SettingsSecurityTab
          secretNames={secretNames}
          secretName={secretName}
          setSecretName={setSecretName}
          secretVal={secretVal}
          setSecretVal={setSecretVal}
          onSaveSecret={onSaveSecret}
          onDeleteSecret={onDeleteSecret}
          confirmSecretName={confirmSecretName}
          setConfirmSecretName={setConfirmSecretName}
          sessions={sessions}
          confirmSignOutOthers={confirmSignOutOthers}
          setConfirmSignOutOthers={setConfirmSignOutOthers}
          onSignOutOtherSessions={onSignOutOtherSessions}
          onSignOutSession={onSignOutSession}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

    </div>
  );
};
