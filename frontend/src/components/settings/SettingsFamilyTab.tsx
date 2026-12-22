import React, { useEffect } from "react";
import type { components } from "../../api/schema";
import { PanText } from "../common/PanText";
import { accountNameWithOwner, maskPan, maskPanText } from "../../lib/pan";

type PanDto = components["schemas"]["PanDto"];
type AccountDto = components["schemas"]["AccountDto"];

function isBrokerAccount(a: AccountDto): boolean {
  if (a.kind === "broker") return true;
  if (a.kind !== "demat") return false;
  const inst = (a.institution || "").trim().toUpperCase();
  return inst !== "CDSL" && inst !== "NSDL";
}

export const SettingsFamilyTab: React.FC<{
  pans: PanDto[];
  accounts: AccountDto[];
  focusAccountId?: number | null;
  focusInstrumentId?: number | null;
  privacy: boolean;
  panForm: { pan: string; label: string; isPrimary: boolean };
  setPanForm: React.Dispatch<React.SetStateAction<{ pan: string; label: string; isPrimary: boolean }>>;
  acctPanDraft: Record<number, string>;
  setAcctPanDraft: React.Dispatch<React.SetStateAction<Record<number, string>>>;
  onUpsertPan: (pan: string, label: string, isPrimary: boolean) => Promise<void>;
  onReassignAccountPan: (accountId: number, ownerPan: string) => Promise<void>;
  onSetAccountLink: (
    accountId: number,
    dematAccountId: number | "outside" | null,
    targetKind?: "demat" | "folio" | "separate",
    instrumentId?: number | null
  ) => Promise<void>;
  setErrMsg: React.Dispatch<React.SetStateAction<string | null>>;
  setStatusMsg: React.Dispatch<React.SetStateAction<string | null>>;
}> = ({
  pans,
  accounts,
  focusAccountId,
  focusInstrumentId,
  privacy,
  panForm,
  setPanForm,
  acctPanDraft,
  setAcctPanDraft,
  onUpsertPan,
  onReassignAccountPan,
  onSetAccountLink,
  setErrMsg,
  setStatusMsg,
}) => {
  useEffect(() => {
    if (focusAccountId === null || focusAccountId === undefined) return;
    const row = document.querySelector(`[data-account-id="${focusAccountId}"]`);
    if (!row) return;
    const fundChoice =
      focusInstrumentId !== null && focusInstrumentId !== undefined
        ? (row.querySelector(
            `[data-folio-instrument-id="${focusInstrumentId}"]`
          ) as HTMLElement | null)
        : null;
    (fundChoice ?? (row.querySelector("select") as HTMLElement | null))?.scrollIntoView({
      block: "center",
      inline: "center",
    });
    (fundChoice ?? (row.querySelector("select") as HTMLElement | null))?.focus();
  }, [focusAccountId, focusInstrumentId, accounts]);

  return (
        <div className="space-y-5">
          <div className="cv-card p-5 space-y-3">
            <h2 className="text-[15px] font-semibold">Add or rename family PAN</h2>
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                setErrMsg(null);
                try {
                  await onUpsertPan(panForm.pan, panForm.label, panForm.isPrimary);
                  setPanForm({ pan: "", label: "", isPrimary: false });
                  setStatusMsg("Family PAN saved.");
                } catch (err) {
                  setErrMsg(err instanceof Error ? err.message : "Failed to save PAN");
                }
              }}
              className="grid grid-cols-1 sm:grid-cols-4 gap-2.5 items-end"
            >
              <label className="block">
                <span className="text-[12px] text-[var(--cv-ink-muted)]">PAN (10 chars)</span>
                <input
                  required
                  maxLength={10}
                  value={panForm.pan}
                  onChange={(e) => setPanForm({ ...panForm, pan: e.target.value.toUpperCase() })}
                  placeholder="ABCDE1234F"
                  className="mt-1 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] font-mono-code text-[13px]"
                />
              </label>
              <label className="block sm:col-span-2">
                <span className="text-[12px] text-[var(--cv-ink-muted)]">Member label</span>
                <input
                  required
                  value={panForm.label}
                  onChange={(e) => setPanForm({ ...panForm, label: e.target.value })}
                  placeholder="e.g. Aarav (Primary)"
                  className="mt-1 w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[13px]"
                />
              </label>
              <div className="flex items-center gap-3">
                <label className="inline-flex items-center gap-1.5 text-[12px]">
                  <input
                    type="checkbox"
                    checked={panForm.isPrimary}
                    onChange={(e) => setPanForm({ ...panForm, isPrimary: e.target.checked })}
                  />
                  <span>Primary</span>
                </label>
                <button
                  type="submit"
                  className="px-3.5 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold transition-colors"
                >
                  Save PAN
                </button>
              </div>
            </form>

            {pans.length === 0 ? (
              <div className="rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)] p-4 text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
                No family members yet. Import a statement or add a PAN above; each person will be
                listed here with their PAN and label.
              </div>
            ) : (
              <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
                <table className="cv-ledger-table">
                  <thead>
                    <tr>
                      <th>PAN</th>
                      <th>Label</th>
                      <th>Role</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pans.map((p) => (
                      <tr key={p.pan_id}>
                        <td className="font-semibold">
                          <PanText pan={p.pan} privacy={privacy} />
                        </td>
                        <td>{maskPanText(p.label)}</td>
                        <td>
                          {p.is_primary ? (
                            <span className="px-2 py-0.5 rounded-[2px] bg-[var(--cv-accent-soft)] text-[var(--cv-accent)] text-[11px] font-semibold">
                              Primary
                            </span>
                          ) : (
                            "Member"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="cv-card p-5 space-y-3">
            <h2 className="text-[15px] font-semibold">Accounts &amp; Folios: who owns what</h2>
            <p className="text-[11.5px] text-[var(--cv-ink-muted)] leading-snug">
              Reassigning an account changes only that account's owner.
            </p>
            {accounts.length === 0 ? (
              <div className="rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)] p-4 text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
                No accounts or folios yet. Import a statement or add a holding to create one; you
                can change which person owns each account here.
              </div>
            ) : (
            <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
              <table className="cv-ledger-table">
                <thead>
                  <tr>
                    <th>Kind</th>
                    <th>Institution</th>
                    <th>Account / Folio</th>
                    <th>Owner PAN</th>
                    <th>Settles into</th>
                    <th>Reassign</th>
                  </tr>
                </thead>
                <tbody>
                  {accounts.map((a) => (
                    <tr
                      key={a.id}
                      data-account-id={a.id}
                      className={
                        focusAccountId === a.id
                          ? "outline outline-2 outline-[var(--cv-accent)] outline-offset-[-2px]"
                          : undefined
                      }
                    >
                      <td>{a.kind}</td>
                      <td className="font-semibold">{a.institution}</td>
                      <td className="font-mono-code text-[12px]">
                        {accountNameWithOwner(a.external_id, a.owner_pan)}
                      </td>
                      <td className="text-[12px]">
                        <PanText pan={a.owner_pan} privacy={privacy} empty="Unassigned" />
                      </td>
                      <td className="text-[12px]">
                        {isBrokerAccount(a) ? (
                          <div className="space-y-1">
                            <div>
                              {a.settles_into_source === "outside" ||
                              (a.settles_into_account_id !== null && a.settles_into_label) ? (
                                <>
                                  Settles into:{" "}
                                  <span className="font-semibold">
                                    {a.settles_into_source === "outside"
                                      ? "A demat that isn't in Chavanni"
                                      : a.settles_into_label}
                                  </span>{" "}
                                  ({a.settles_into_source === "user" ||
                                  a.settles_into_source === "outside"
                                    ? "your choice"
                                    : a.settles_into_source === "files"
                                      ? "from your files"
                                      : "only demat"})
                                </>
                              ) : (
                                <>Settles into: not known</>
                              )}
                            </div>
                            {(a.settles_into_source === "user" ||
                              a.settles_into_source === "outside") &&
                              (a.stored_link_account_id !== null ||
                                a.stored_link_outside_demat === true) &&
                              a.proven_link_account_id !== null &&
                              a.proven_link_account_id !== a.stored_link_account_id && (
                                <div className="text-[11px] text-[var(--cv-warning)]">
                                  Your files show {a.proven_link_label}; your choice is used.
                                </div>
                              )}
                            <select
                              aria-label={`Settles into for ${a.institution} ${a.external_id}`}
                              value={
                                a.settles_into_source === "outside"
                                  ? "outside"
                                  : a.settles_into_account_id !== null
                                    ? String(a.settles_into_account_id)
                                    : ""
                              }
                              onChange={async (e) => {
                                const next =
                                  e.target.value === ""
                                    ? null
                                    : e.target.value === "outside"
                                      ? "outside"
                                      : Number(e.target.value);
                                setErrMsg(null);
                                try {
                                  await onSetAccountLink(a.id, next, "demat");
                                  setStatusMsg(
                                    next === null
                                      ? `Cleared the demat choice for ${a.institution} · ${a.external_id}.`
                                      : next === "outside"
                                        ? `Set ${a.institution} · ${a.external_id} to a demat outside Chavanni.`
                                        : `Set the demat for ${a.institution} · ${a.external_id}.`
                                  );
                                } catch (err) {
                                  setErrMsg(err instanceof Error ? err.message : "Failed to save the link");
                                }
                              }}
                              className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px]"
                            >
                              <option
                                value=""
                                disabled={
                                  a.settles_into_source !== "user" &&
                                  a.settles_into_source !== "outside"
                                }
                              >
                                {a.settles_into_source === "files"
                                  ? "From your files"
                                  : a.settles_into_source === "only"
                                    ? "Only demat"
                                    : "Not known"}
                              </option>
                              {(a.demat_choices ?? []).map((c) => (
                                <option key={c.account_id} value={c.account_id}>
                                  {c.label}
                                </option>
                              ))}
                              <option value="outside">A demat that isn&apos;t in Chavanni</option>
                            </select>
                            {(a.folio_links ?? []).map((fl) => (
                              <div key={fl.instrument_id} className="space-y-1">
                                <div>
                                  Fund folio for {fl.instrument_name}:{" "}
                                  {fl.separate_units ? (
                                    <span className="font-semibold">these are separate units</span>
                                  ) : fl.settles_into_folio_account_id !== null &&
                                    fl.settles_into_folio_label ? (
                                    <>
                                      <span className="font-semibold">
                                        {fl.settles_into_folio_label}
                                      </span>{" "}
                                      (your choice)
                                    </>
                                  ) : (
                                    <>not linked</>
                                  )}
                                </div>
                                {fl.blocked && (
                                  <div className="text-[11px] text-[var(--cv-warning)]">
                                    Not used: {fl.blocked_reason ?? "the records contradict this choice."}
                                  </div>
                                )}
                                <select
                                  aria-label={`Fund folio for ${a.institution} ${a.external_id} ${fl.instrument_name}`}
                                  data-folio-instrument-id={fl.instrument_id}
                                  value={
                                    fl.separate_units
                                      ? "__separate__"
                                      : fl.stored_folio_account_id !== null
                                        ? String(fl.stored_folio_account_id)
                                        : ""
                                  }
                                  onChange={async (e) => {
                                    const raw = e.target.value;
                                    setErrMsg(null);
                                    try {
                                      if (raw === "__separate__") {
                                        await onSetAccountLink(
                                          a.id,
                                          null,
                                          "separate",
                                          fl.instrument_id
                                        );
                                        setStatusMsg(
                                          `Marked the fund units in ${a.institution} · ${a.external_id} (${fl.instrument_name}) as separate.`
                                        );
                                      } else if (raw === "") {
                                        await onSetAccountLink(a.id, null, "folio", fl.instrument_id);
                                        setStatusMsg(
                                          `Cleared the fund folio link for ${a.institution} · ${a.external_id} (${fl.instrument_name}).`
                                        );
                                      } else {
                                        await onSetAccountLink(
                                          a.id,
                                          Number(raw),
                                          "folio",
                                          fl.instrument_id
                                        );
                                        setStatusMsg(
                                          `Set the fund folio for ${a.institution} · ${a.external_id} (${fl.instrument_name}).`
                                        );
                                      }
                                    } catch (err) {
                                      setErrMsg(err instanceof Error ? err.message : "Failed to save the link");
                                    }
                                  }}
                                  className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px]"
                                >
                                  <option value="">Not linked</option>
                                  {(fl.folio_choices ?? []).map((c) => (
                                    <option key={c.account_id} value={c.account_id}>
                                      {c.label}
                                    </option>
                                  ))}
                                  <option value="__separate__">These are separate units</option>
                                </select>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <span className="text-[var(--cv-ink-muted)]">—</span>
                        )}
                      </td>
                      <td>
                        <div className="flex items-center gap-1.5">
                          <select
                            aria-label={`Owner PAN for ${a.institution} ${a.external_id}`}
                            value={acctPanDraft[a.id] ?? a.owner_pan ?? ""}
                            onChange={(e) =>
                              setAcctPanDraft({ ...acctPanDraft, [a.id]: e.target.value })
                            }
                            className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] font-mono-code text-[12px]"
                          >
                            <option value="">Select PAN…</option>
                            {pans.map((p) => (
                              <option key={p.pan_id} value={p.pan}>
                                {maskPan(p.pan)} ({maskPanText(p.label)})
                              </option>
                            ))}
                          </select>
                          <button
                            type="button"
                            onClick={async () => {
                              const target = acctPanDraft[a.id] ?? a.owner_pan;
                              if (!target) return;
                              setErrMsg(null);
                              try {
                                await onReassignAccountPan(a.id, target);
                                setStatusMsg(
                                  `Updated PAN for ${a.institution} · ${a.external_id}.`
                                );
                              } catch (err) {
                                setErrMsg(
                                  err instanceof Error ? err.message : "Failed to reassign PAN"
                                );
                              }
                            }}
                            className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule-strong)] text-[12px] font-semibold hover:border-[var(--cv-accent)]"
                          >
                            Apply
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            )}
          </div>
        </div>
  );
};
