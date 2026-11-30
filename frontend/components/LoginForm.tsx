"use client";

import { useRouter } from "next/navigation";
import { useActionState, useEffect } from "react";

import { ApiError, getMe, login } from "@/lib/api";

const DEMO_ACCOUNTS = ["analyst@example.com", "manager@example.com", "admin@example.com"];

export default function LoginForm() {
  const router = useRouter();

  // Already signed in (a valid cookie from an earlier visit): go straight to chat.
  useEffect(() => {
    getMe().then(
      () => router.replace("/"),
      () => {},
    );
  }, [router]);

  const [error, submit, pending] = useActionState(
    async (_previous: string | null, form: FormData): Promise<string | null> => {
      try {
        await login(String(form.get("email") ?? ""), String(form.get("password") ?? ""));
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) {
          return "Incorrect email or password.";
        }
        return "Could not reach the server. Please try again.";
      }
      router.replace("/");
      return null;
    },
    null,
  );

  return (
    <form className="login-card" action={submit}>
      <h1>Sign in</h1>
      <p className="muted">Enterprise AI Operations Pilot</p>

      <label>
        Email
        <input name="email" type="email" autoComplete="username" required autoFocus />
      </label>
      <label>
        Password
        <input
          name="password"
          type="password"
          autoComplete="current-password"
          maxLength={256}
          required
        />
      </label>

      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}

      <button type="submit" disabled={pending}>
        {pending ? "Signing in…" : "Sign in"}
      </button>

      <p className="muted small">
        Demo accounts: {DEMO_ACCOUNTS.join(", ")}. The password is <code>DEMO_PASSWORD</code>{" "}
        from <code>.env</code>.
      </p>
    </form>
  );
}
