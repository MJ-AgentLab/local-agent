process.env.NEXT_TELEMETRY_DISABLED = "1";
process.env.COPILOTKIT_TELEMETRY_DISABLED = "true";

export default {
  poweredByHeader: false,
  compress: false,
  devIndicators: false,
  serverExternalPackages: ["@copilotkit/runtime", "@ag-ui/client"],
  async headers() {
    return [{
      source: "/:path*",
      headers: [
        { key: "Content-Security-Policy", value: "default-src 'self'; connect-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'self'" },
        { key: "Referrer-Policy", value: "no-referrer" },
        { key: "X-Content-Type-Options", value: "nosniff" },
      ],
    }];
  },
};
