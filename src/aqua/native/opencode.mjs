// Native service discovery and authentication come from the supported OpenCode SDK.
// The notification travels on stdin, never through a size-limited process command line.
import { Service } from "@opencode/client/service";

try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const { sessionID, payload, serviceFile } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const endpoint = await Service.discover(serviceFile ? { file: serviceFile } : {});
  if (!endpoint) throw new Error("No compatible running service");
  const response = await fetch(new URL(`/api/session/${encodeURIComponent(sessionID)}/synthetic`, endpoint.url), {
    method: "POST",
    headers: { ...Service.headers(endpoint), "content-type": "application/json" },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error("Admission unconfirmed");
  process.stdout.write(await response.text());
} catch {
  // Never expose credentials, answer content, or the native response in diagnostics.
  process.stderr.write("OpenCode admission unconfirmed\n");
  process.exitCode = 1;
}
