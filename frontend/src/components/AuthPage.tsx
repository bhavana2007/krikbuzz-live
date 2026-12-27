import { useState, type FormEvent } from "react";
import { ArrowLeft, LoaderCircle, ShieldCheck, Sparkles } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/useAuth";

export function AuthPage() {
  const { signIn, signUp, busy } = useAuth();
  const navigate = useNavigate();
  const [isSignup, setIsSignup] = useState(false);
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    try {
      if (isSignup) await signUp(email, password, name);
      else await signIn(email, password);
      navigate("/match/demo");
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Authentication failed.",
      );
    }
  }

  return (
    <main className="auth-page">
      <div className="auth-glow" aria-hidden="true" />
      <section className="auth-card">
        <Link className="back-link" to="/match/demo">
          <ArrowLeft size={16} /> Back to match
        </Link>
        <div className="auth-mark"><span>K</span></div>
        <p className="eyebrow">KRiKBUZZ LIVE</p>
        <h1>{isSignup ? "Join the match." : "Welcome back."}</h1>
        <p className="muted auth-intro">
          {isSignup
            ? "Create your fan account to predict, chat and climb the leaderboard."
            : "Sign in to make over predictions and join the live conversation."}
        </p>
        <form className="auth-form" onSubmit={submit}>
          {isSignup && (
            <label>
              Your name
              <input
                autoComplete="name"
                maxLength={120}
                onChange={(event) => setName(event.target.value)}
                required
                value={name}
              />
            </label>
          )}
          <label>
            Email address
            <input
              autoComplete="email"
              onChange={(event) => setEmail(event.target.value)}
              required
              type="email"
              value={email}
            />
          </label>
          <label>
            Password
            <input
              autoComplete={isSignup ? "new-password" : "current-password"}
              minLength={isSignup ? 8 : undefined}
              onChange={(event) => setPassword(event.target.value)}
              required
              type="password"
              value={password}
            />
            {isSignup && <small>Use at least 8 characters.</small>}
          </label>
          {error && <p className="form-error" role="alert">{error}</p>}
          <button className="button button-primary full-width" disabled={busy}>
            {busy ? <LoaderCircle className="spin" size={18} /> : <ShieldCheck size={18} />}
            {busy ? "Please wait…" : isSignup ? "Create fan account" : "Sign in"}
          </button>
        </form>
        <p className="auth-switch">
          {isSignup ? "Already have an account?" : "New to Krikbuzz?"}{" "}
          <button
            className="text-button"
            onClick={() => {
              setIsSignup(!isSignup);
              setError("");
            }}
            type="button"
          >
            {isSignup ? "Sign in" : "Create an account"}
          </button>
        </p>
        <div className="auth-assurance"><Sparkles size={14} /> Your match is waiting.</div>
      </section>
    </main>
  );
}
