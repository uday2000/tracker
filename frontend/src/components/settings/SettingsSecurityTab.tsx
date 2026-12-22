import React from "react";
import { SettingsSecretsCard } from "./SettingsSecretsCard";
import { SettingsSessionsCard } from "./SettingsSessionsCard";
import type { components } from "../../api/schema";

type SessionDto = components["schemas"]["SessionDto"];

export const SettingsSecurityTab: React.FC<{
  secretNames: string[];
  secretName: string;
  setSecretName: React.Dispatch<React.SetStateAction<string>>;
  secretVal: string;
  setSecretVal: React.Dispatch<React.SetStateAction<string>>;
  onSaveSecret: (name: string, value: string) => Promise<void>;
  onDeleteSecret: (name: string) => Promise<void>;
  confirmSecretName: string | null;
  setConfirmSecretName: React.Dispatch<React.SetStateAction<string | null>>;
  sessions: SessionDto[];
  confirmSignOutOthers: boolean;
  setConfirmSignOutOthers: React.Dispatch<React.SetStateAction<boolean>>;
  onSignOutOtherSessions: () => Promise<number>;
  onSignOutSession: (id: number) => Promise<void>;
  setErrMsg: React.Dispatch<React.SetStateAction<string | null>>;
  setStatusMsg: React.Dispatch<React.SetStateAction<string | null>>;
  [unusedPasskeyProps: string]: unknown;
}> = (props) => {
  const {
    secretNames,
    secretName,
    setSecretName,
    secretVal,
    setSecretVal,
    onSaveSecret,
    onDeleteSecret,
    confirmSecretName,
    setConfirmSecretName,
    sessions,
    confirmSignOutOthers,
    setConfirmSignOutOthers,
    onSignOutOtherSessions,
    onSignOutSession,
    setErrMsg,
    setStatusMsg,
  } = props;
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <SettingsSecretsCard
          secretNames={secretNames}
          secretName={secretName}
          setSecretName={setSecretName}
          secretVal={secretVal}
          setSecretVal={setSecretVal}
          onSaveSecret={onSaveSecret}
          onDeleteSecret={onDeleteSecret}
          confirmSecretName={confirmSecretName}
          setConfirmSecretName={setConfirmSecretName}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
        <SettingsSessionsCard
          sessions={sessions}
          confirmSignOutOthers={confirmSignOutOthers}
          setConfirmSignOutOthers={setConfirmSignOutOthers}
          onSignOutOtherSessions={onSignOutOtherSessions}
          onSignOutSession={onSignOutSession}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      </div>
    </div>
  );
};
