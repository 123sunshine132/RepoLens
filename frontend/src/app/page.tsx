"use client";

import { useCallback, useEffect, useState } from "react";

interface ComponentStatus {
  status: "ok" | "error";
  detail?: string | null;
}

interface HealthResponse {
  status: "ok" | "degraded";
  version: string;
  environment: string;
  components: Record<string, ComponentStatus>;
}

const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000/api/v1";

export default function HomePage() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(true);

  const fetchHealth = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const resp = await fetch(`${API_BASE_URL}/health`, { cache: "no-store" });
      const data = (await resp.json()) as HealthResponse;
      setHealth(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to connect to backend");
      setHealth(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchHealth();
  }, [fetchHealth]);

  return (
    <main className="mx-auto flex max-w-4xl flex-col gap-8 px-6 py-16">
      <header className="flex flex-col gap-2">
        <span className="text-xs font-semibold uppercase tracking-widest text-sky-400">
          Phase 0 · Infrastructure Baseline
        </span>
        <h1 className="text-3xl font-bold tracking-tight text-white">
          RepoLens — Structure-Aware Codebase RAG Agent
        </h1>
        <p className="text-sm text-slate-400">
          后端健康检查接入地址：<code className="text-slate-200">{API_BASE_URL}/health</code>
        </p>
      </header>

      <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-6">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-lg font-semibold text-white">基础设施健康状态</h2>
          <button
            type="button"
            onClick={() => void fetchHealth()}
            disabled={loading}
            className="rounded-lg bg-sky-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-sky-500 disabled:opacity-50"
          >
            {loading ? "检查中..." : "重新检测"}
          </button>
        </div>

        {error && (
          <div className="rounded-lg border border-rose-800 bg-rose-950/60 p-4 text-sm text-rose-200">
            无法连接后端服务：{error}
          </div>
        )}

        {health && (
          <div className="space-y-4">
            <div className="flex items-center gap-3 text-sm">
              <span
                className={`inline-flex items-center rounded-full px-2.5 py-0.5 font-medium ${
                  health.status === "ok"
                    ? "bg-emerald-950 text-emerald-300 ring-1 ring-emerald-700"
                    : "bg-amber-950 text-amber-300 ring-1 ring-amber-700"
                }`}
              >
                系统状态：{health.status.toUpperCase()}
              </span>
              <span className="text-slate-400">版本 v{health.version}</span>
              <span className="text-slate-400">环境 {health.environment}</span>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              {Object.entries(health.components).map(([name, item]) => (
                <div
                  key={name}
                  className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/70 px-4 py-3"
                >
                  <div>
                    <div className="font-mono text-sm font-medium text-slate-200">{name}</div>
                    {item.detail && (
                      <div className="text-xs text-rose-400">{item.detail}</div>
                    )}
                  </div>
                  <span
                    className={`font-mono text-xs font-semibold ${
                      item.status === "ok" ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {item.status.toUpperCase()}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}
      </section>
    </main>
  );
}
