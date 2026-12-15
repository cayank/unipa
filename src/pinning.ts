import { runMachO } from "./macho/run";

export const buildPinningLibrary = async (app: string, output: string, bypassJailbreak = false): Promise<string> => {
  const args = ["--app", app, "--output", output];
  bypassJailbreak && args.push("--bypass-jailbreak");
  const result = await runMachO<{ output: string }>("build-pinning", args);
  return result.output;
};
