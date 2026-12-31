process.env.COPILOTKIT_TELEMETRY_DISABLED = "true";
process.env.AWI_AGENT_URL = "http://agent:8000";
globalThis.fetch = async () => { throw new Error("Offline tests only"); };
