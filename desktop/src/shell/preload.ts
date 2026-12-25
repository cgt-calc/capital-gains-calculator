// The whole list of what the screens may ask for.
import { contextBridge, ipcRenderer, webUtils } from "electron";
import type { Doing, Reading, Results, Run } from "./checks";

export interface Figures {
  disposals: string;
  proceeds: string;
  costs: string;
  gain: string;
  taxable: string;
}

export interface Checks {
  results: Results;
  // The remembered files with their real places, for this screen only.
  files: { place: string; path: string }[];
  handList: string[];
  limits: { words: number; note: number };
  lines: string[];
  // This start's reading of the remembered files, if there were any.
  reading: Reading | undefined;
}

export type Answer = "hand" | "note" | "words" | "verdict" | "asked";

const desktop = {
  platform: process.platform,
  painted: (at: number): void => ipcRenderer.send("painted", at),
  onRecorded: (action: () => void): void => {
    ipcRenderer.once("recorded", () => action());
  },
  calculate: (): Promise<Figures> => ipcRenderer.invoke("calculate"),
  savePdf: (): Promise<string> => ipcRenderer.invoke("save-pdf"),
  savePicture: (typeface: string): Promise<string> => ipcRenderer.invoke("save-picture", typeface),
  checks: (): Promise<Checks> => ipcRenderer.invoke("checks"),
  addFile: (): Promise<Checks> => ipcRenderer.invoke("add-file"),
  dropFile: (file: File): Promise<Checks> => ipcRenderer.invoke("drop-file", webUtils.getPathForFile(file)),
  // The item is a place in the hand list, or a remembered file's place.
  answer: (kind: Answer, value: string, item?: number | string): Promise<Checks> =>
    ipcRenderer.invoke("answer", kind, value, item),
  ranAnimation: (run: Omit<Run, "hz">): Promise<Checks> => ipcRenderer.invoke("ran-animation", run),
  used: (doing: Doing, gaps: number[]): Promise<void> => ipcRenderer.invoke("used", doing, gaps),
  reopen: (): Promise<void> => ipcRenderer.invoke("reopen"),
  saveResults: (): Promise<string> => ipcRenderer.invoke("save-results"),
  copySummary: (): Promise<void> => ipcRenderer.invoke("copy-summary"),
};

export type Desktop = typeof desktop;

contextBridge.exposeInMainWorld("desktop", desktop);
