import { Container } from "@cloudflare/containers";
import { createFrontDoor } from "./front-door.js";

export class DropBoxContainer extends Container {
  defaultPort = 8080;
  sleepAfter = "5m";
  enableInternet = true;

  constructor(ctx, env) {
    super(ctx, env);
    this.envVars = { DROPBOX_MODE: "prep-only" };
    if (env.ACOUSTID_API_KEY) this.envVars.ACOUSTID_API_KEY = env.ACOUSTID_API_KEY;
  }

  async fetch(request) {
    if (request.method !== "PUT" && !this.ctx.container.running) {
      return Response.json({ reason: "The upload session expired. Upload the album again." }, { status: 410 });
    }
    // Every uploaded chunk renews activity. A live preparation stream also
    // holds the SDK's in-flight request open through the final cleanup.
    return this.containerFetch(request);
  }
}

export default { fetch: createFrontDoor() };
