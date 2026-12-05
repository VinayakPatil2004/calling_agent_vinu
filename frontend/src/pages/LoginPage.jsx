import React, { useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { Lock, User, ArrowRight, Eye, EyeOff, AlertCircle, ShieldCheck } from "lucide-react";
import { useAuth } from "../auth/rbac";
import { ApiError, assetUrl } from "../api/client";

export default function LoginPage() {
  const { user, login } = useAuth();
  const navigate = useNavigate();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState(null);

  if (user) {
    return <Navigate to="/dashboard" replace />;
  }

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError(null);
    const cleanUsername = username.trim();
    if (!cleanUsername) {
      setError("Please enter your administrator username.");
      return;
    }
    if (!password) {
      setError("Please enter your password.");
      return;
    }

    setIsLoading(true);
    try {
      await login(cleanUsername, password);
      navigate("/dashboard", { replace: true });
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError("Unable to reach authentication service. Verify the FastAPI server is running.");
      }
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div
      className="relative min-h-screen w-full flex flex-col items-center justify-center p-4 sm:p-6"
      style={{ background: "var(--color-surface)", fontFamily: "var(--font-sans)" }}
    >
      <div
        className="w-full max-w-[400px]"
        style={{
          background: "var(--color-surface-card)",
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-lg)",
          boxShadow: "var(--shadow-card)",
        }}
      >
        <div className="p-7 sm:p-8">
          <div className="text-center mb-6">
            <img
              src={assetUrl("citilinc-logo.png")}
              alt="NMSCDCL Nashik CityLinc"
              className="size-14 rounded-full object-cover bg-white mx-auto mb-3 ring-1 ring-black/10"
            />
            <div
              className="text-[11px] font-bold uppercase tracking-wider mb-1"
              style={{ color: "var(--color-accent)" }}
            >
              NMSCDCL · Nashik CityLinc
            </div>
            <h1 className="text-lg font-bold heading-tight" style={{ color: "var(--color-text-primary)" }}>
              Operations Admin Console
            </h1>
            <p className="text-[13px] mt-1" style={{ color: "var(--color-text-muted)" }}>
              Sign in with your assigned municipal RBAC credentials.
            </p>
          </div>

          <form onSubmit={handleSubmit} className="space-y-4">
            {error && (
              <div
                role="alert"
                className="p-3 rounded-md text-[13px] flex items-start gap-2"
                style={{
                  background: "var(--color-danger-subtle)",
                  border: "1px solid rgba(200,75,75,0.22)",
                  color: "var(--color-danger)",
                }}
              >
                <AlertCircle className="size-4 shrink-0 mt-0.5" />
                <span className="font-medium">{error}</span>
              </div>
            )}

            <div>
              <label
                htmlFor="login-username"
                className="block text-[13px] font-medium mb-1.5"
                style={{ color: "var(--color-text-primary)" }}
              >
                Username
              </label>
              <div
                className="relative rounded-md flex items-center px-3 h-10 transition-theme"
                style={{ border: "1px solid var(--color-border)", background: "var(--color-surface-inset)" }}
              >
                <User className="size-4 shrink-0 mr-2.5" style={{ color: "var(--color-text-muted)" }} />
                <input
                  id="login-username"
                  name="username"
                  type="text"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="Enter username"
                  autoComplete="username"
                  required
                  className="w-full bg-transparent placeholder-neutral-400 text-[13px] font-medium outline-none"
                  style={{ color: "var(--color-text-primary)" }}
                />
              </div>
            </div>

            <div>
              <label
                htmlFor="login-password"
                className="block text-[13px] font-medium mb-1.5"
                style={{ color: "var(--color-text-primary)" }}
              >
                Password
              </label>
              <div
                className="relative rounded-md flex items-center px-3 h-10 transition-theme"
                style={{ border: "1px solid var(--color-border)", background: "var(--color-surface-inset)" }}
              >
                <Lock className="size-4 shrink-0 mr-2.5" style={{ color: "var(--color-text-muted)" }} />
                <input
                  id="login-password"
                  name="password"
                  type={showPassword ? "text" : "password"}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="Enter password"
                  autoComplete="current-password"
                  required
                  className="w-full bg-transparent placeholder-neutral-400 text-[13px] font-medium outline-none"
                  style={{ color: "var(--color-text-primary)" }}
                />
                <button
                  type="button"
                  aria-label={showPassword ? "Hide password" : "Show password"}
                  onClick={() => setShowPassword((v) => !v)}
                  className="p-1 transition-theme ml-1 cursor-pointer"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {showPassword ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
                </button>
              </div>
            </div>

            <div className="pt-1">
              <button
                type="submit"
                disabled={isLoading}
                className="w-full h-10 rounded-md text-white font-semibold text-[13px] flex items-center justify-center gap-2 transition-theme btn-press focus-ring cursor-pointer disabled:opacity-75"
                style={{ background: "var(--color-accent)" }}
              >
                {isLoading ? (
                  <span className="flex items-center gap-2">
                    <span className="size-3.5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                    <span>Authenticating…</span>
                  </span>
                ) : (
                  <>
                    <span>Sign In</span>
                    <ArrowRight className="size-3.5" />
                  </>
                )}
              </button>
            </div>
          </form>
        </div>

        <div
          className="px-7 py-4 flex items-center justify-center gap-1.5 text-[11px] text-center"
          style={{ borderTop: "1px solid var(--color-border)", color: "var(--color-text-muted)" }}
        >
          <ShieldCheck className="size-3.5 shrink-0" />
          <span>PILOT_MODE_ENABLED=False · Main PBX 0253-2570000 Preserved</span>
        </div>
      </div>
    </div>
  );
}
