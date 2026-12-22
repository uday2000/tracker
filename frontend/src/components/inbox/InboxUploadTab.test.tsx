import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { InboxImportState } from "../../hooks/useInboxImport";
import { InboxUploadTab } from "./InboxUploadTab";

function state(): InboxImportState {
  return {
    files: [],
    dragActive: false,
    setDragActive: vi.fn(),
    fileInputRef: { current: null },
    password: "",
    setPassword: vi.fn(),
    sourceKind: "",
    setSourceKind: vi.fn(),
    stepText: "",
    batchItems: [],
    commitResult: null,
    previewing: false,
    previewSlow: false,
    committing: false,
    error: null,
    guideOpen: false,
    setGuideOpen: vi.fn(),
    addFiles: vi.fn(),
    removeFile: vi.fn(),
    clearAllFiles: vi.fn(),
    handlePreview: vi.fn(),
    downloadCsvTemplate: vi.fn(),
    currentStep: 1,
  } as unknown as InboxImportState;
}

describe("InboxUploadTab", () => {
  it("offers the HDFC Securities AGTS tradebook as a format override", () => {
    render(<InboxUploadTab s={state()} pans={[]} accounts={[]} privacy={false} />);

    const format = screen.getByLabelText("Format override");
    expect(format).toContainElement(
      screen.getByRole("option", {
        name: "HDFC Securities Equity Trade Report (AGTS CSV)",
      })
    );
    fireEvent.change(format, { target: { value: "hdfc_tradebook" } });
  });
});
