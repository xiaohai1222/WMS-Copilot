import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import { AppShell } from "@/components/layout/app-shell";
import { AuthProvider } from "@/components/providers/auth-provider";
import { DataModeProvider } from "@/components/providers/data-mode";
import { ShellChromeProvider } from "@/components/providers/shell-chrome";
import { WorkbenchProvider } from "@/components/providers/workbench-state";
import "./globals.css";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "WMS-Copilot 跨境云仓智能运维",
  description: "流式诊断、工具调用、原文引用与人工审批工作台。",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="zh-CN" className={`${geistSans.variable} ${geistMono.variable} h-full h-dvh antialiased`}>
      <body className="h-full h-dvh min-h-0 overflow-hidden bg-white">
        <DataModeProvider>
          <AuthProvider>
            <ShellChromeProvider>
              <WorkbenchProvider>
                <AppShell>{children}</AppShell>
              </WorkbenchProvider>
            </ShellChromeProvider>
          </AuthProvider>
        </DataModeProvider>
      </body>
    </html>
  );
}
