"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { Button } from "@/components/ui/button";

export interface ConfirmDialogOptions {
  title: string;
  description?: string;
  confirmText?: string;
  cancelText?: string;
  destructive?: boolean;
}

export interface PromptDialogOptions {
  title: string;
  description?: string;
  placeholder?: string;
  defaultValue?: string;
  inputType?: "text" | "password";
  confirmText?: string;
  cancelText?: string;
  required?: boolean;
}

interface ActionDialogContextValue {
  confirm: (options: ConfirmDialogOptions) => Promise<boolean>;
  prompt: (options: PromptDialogOptions) => Promise<string | null>;
}

type ActiveDialog =
  | {
      kind: "confirm";
      options: ConfirmDialogOptions;
      resolve: (value: boolean) => void;
    }
  | {
      kind: "prompt";
      options: PromptDialogOptions;
      resolve: (value: string | null) => void;
    };

const ActionDialogContext = createContext<ActionDialogContextValue | null>(null);

export function ActionDialogProvider({ children }: { children: ReactNode }) {
  const [dialog, setDialog] = useState<ActiveDialog | null>(null);
  const [inputValue, setInputValue] = useState("");
  const [errorText, setErrorText] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const confirmBtnRef = useRef<HTMLButtonElement | null>(null);
  const dialogRef = useRef<ActiveDialog | null>(null);

  useEffect(() => {
    dialogRef.current = dialog;
  }, [dialog]);

  const closeWithCancel = useCallback(() => {
    const current = dialogRef.current;
    if (!current) return;
    dialogRef.current = null;
    setDialog(null);
    setErrorText(null);
    if (current.kind === "confirm") {
      current.resolve(false);
    } else {
      current.resolve(null);
    }
  }, []);

  const submitDialog = useCallback(() => {
    const current = dialogRef.current;
    if (!current) return;
    if (current.kind === "confirm") {
      dialogRef.current = null;
      setDialog(null);
      current.resolve(true);
      return;
    }
    const trimmed = inputValue.trim();
    if (current.options.required && !trimmed) {
      setErrorText("请输入有效内容");
      inputRef.current?.focus();
      return;
    }
    dialogRef.current = null;
    setDialog(null);
    setErrorText(null);
    current.resolve(inputValue);
  }, [inputValue]);

  const confirm = useCallback((options: ConfirmDialogOptions) => {
    return new Promise<boolean>((resolve) => {
      if (dialogRef.current) {
        if (dialogRef.current.kind === "confirm") {
          dialogRef.current.resolve(false);
        } else {
          dialogRef.current.resolve(null);
        }
      }
      const next: ActiveDialog = { kind: "confirm", options, resolve };
      dialogRef.current = next;
      setErrorText(null);
      setDialog(next);
    });
  }, []);

  const prompt = useCallback((options: PromptDialogOptions) => {
    return new Promise<string | null>((resolve) => {
      if (dialogRef.current) {
        if (dialogRef.current.kind === "confirm") {
          dialogRef.current.resolve(false);
        } else {
          dialogRef.current.resolve(null);
        }
      }
      const next: ActiveDialog = { kind: "prompt", options, resolve };
      dialogRef.current = next;
      setInputValue(options.defaultValue ?? "");
      setErrorText(null);
      setDialog(next);
    });
  }, []);

  useEffect(() => {
    if (!dialog) return;
    const timer = window.setTimeout(() => {
      if (dialog.kind === "prompt") {
        inputRef.current?.focus();
        inputRef.current?.select();
      } else {
        confirmBtnRef.current?.focus();
      }
    }, 0);
    return () => window.clearTimeout(timer);
  }, [dialog]);

  useEffect(() => {
    if (!dialog) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        closeWithCancel();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [dialog, closeWithCancel]);

  return (
    <ActionDialogContext.Provider value={{ confirm, prompt }}>
      {children}
      {dialog ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 px-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="action-dialog-title"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) closeWithCancel();
          }}
        >
          <div className="w-full max-w-md rounded-lg border border-line bg-white p-5 shadow-lg">
            <h3 id="action-dialog-title" className="text-sm font-semibold text-ink">
              {dialog.options.title}
            </h3>
            {dialog.options.description ? (
              <p className="mt-1.5 text-xs leading-relaxed text-muted">
                {dialog.options.description}
              </p>
            ) : null}

            {dialog.kind === "prompt" ? (
              <form
                className="mt-3.5"
                onSubmit={(e) => {
                  e.preventDefault();
                  submitDialog();
                }}
              >
                <input
                  ref={inputRef}
                  type={dialog.options.inputType ?? "text"}
                  value={inputValue}
                  placeholder={dialog.options.placeholder}
                  onChange={(e) => {
                    setInputValue(e.target.value);
                    if (errorText) setErrorText(null);
                  }}
                  className="w-full rounded-md border border-line bg-white px-3 py-2 text-sm text-ink outline-none transition focus:border-ink"
                />
                {errorText ? (
                  <p className="mt-1.5 text-xs text-red-600">{errorText}</p>
                ) : null}
                <div className="mt-4 flex items-center justify-end gap-2">
                  <Button type="button" size="sm" variant="ghost" onClick={closeWithCancel}>
                    {dialog.options.cancelText ?? "取消"}
                  </Button>
                  <Button type="submit" size="sm">
                    {dialog.options.confirmText ?? "确认"}
                  </Button>
                </div>
              </form>
            ) : (
              <div className="mt-4 flex items-center justify-end gap-2">
                <Button type="button" size="sm" variant="ghost" onClick={closeWithCancel}>
                  {dialog.options.cancelText ?? "取消"}
                </Button>
                <Button
                  ref={confirmBtnRef}
                  type="button"
                  size="sm"
                  className={
                    dialog.options.destructive
                      ? "bg-red-600 text-white hover:bg-red-700"
                      : undefined
                  }
                  onClick={submitDialog}
                >
                  {dialog.options.confirmText ?? "确认"}
                </Button>
              </div>
            )}
          </div>
        </div>
      ) : null}
    </ActionDialogContext.Provider>
  );
}

export function useActionDialog(): ActionDialogContextValue {
  const ctx = useContext(ActionDialogContext);
  if (!ctx) {
    throw new Error("useActionDialog must be used within ActionDialogProvider");
  }
  return ctx;
}
