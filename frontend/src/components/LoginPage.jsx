import { readErrorDetail } from '../api.js';
import { useEffect, useState } from 'react';
import { LogIn, UserPlus, Mail, Lock, User } from 'lucide-react';

export default function LoginPage({ onAuthSuccess }) {
  const [mode, setMode] = useState('login'); // 'login' | 'register'
  const [options, setOptions] = useState({ registration_enabled: false, demo_enabled: false });

  useEffect(() => {
    let active = true;
    fetch('/api/auth/options', { cache: 'no-store' })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (active && data) setOptions(data);
      })
      .catch(() => {});
    return () => { active = false; };
  }, []);

  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setLoading(true);

    const endpoint = mode === 'login' ? '/api/auth/login' : '/api/auth/register';
    const body =
      mode === 'login'
        ? { email, password }
        : { email, password, display_name: displayName };

    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const detail = await readErrorDetail(res, 'Authentication failed');
        throw new Error(detail);
      }
      const data = await res.json();
      onAuthSuccess(data.user, data.tokens || data);
    } catch (err) {
      setError(err.message || 'Something went wrong');
    } finally {
      setLoading(false);
    }
  };

  const handleDemo = async () => {
    setError('');
    setLoading(true);
    try {
      const res = await fetch('/api/auth/demo', { method: 'POST' });
      if (!res.ok) {
        const detail = await readErrorDetail(res, 'Demo login failed');
        throw new Error(detail);
      }
      const data = await res.json();
      onAuthSuccess(data.user, data.tokens || data);
    } catch (err) {
      setError(err.message || 'Demo mode unavailable');
    } finally {
      setLoading(false);
    }
  };

  return (
    <main className="auth-page">
      <div className="auth-card">
        <h1 className="auth-title">
          {mode === 'login' ? <LogIn size={28} /> : <UserPlus size={28} />}
          {mode === 'login' ? ' Welcome Back' : ' Create Account'}
        </h1>

        {error && <div className="auth-error" role="alert">{error}</div>}

        <form onSubmit={handleSubmit} className="auth-form">
          {mode === 'register' && (
            <div className="auth-field">
              <User size={18} className="auth-field-icon" aria-hidden="true" />
              <input
                id="auth-display-name"
                className="auth-input"
                type="text"
                autoComplete="name"
                aria-label="Display name"
                placeholder="Display name"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                required
              />
            </div>
          )}

          <div className="auth-field">
            <Mail size={18} className="auth-field-icon" aria-hidden="true" />
            <input
              id="auth-email"
              className="auth-input"
              type="email"
              autoComplete="email"
              aria-label="Email"
              placeholder="Email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
            />
          </div>

          <div className="auth-field">
            <Lock size={18} className="auth-field-icon" aria-hidden="true" />
            <input
              id="auth-password"
              className="auth-input"
              type="password"
              autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
              aria-label="Password"
              aria-describedby={mode === 'register' ? 'auth-password-hint' : undefined}
              placeholder={mode === 'register' ? 'Password (min. 8 characters)' : 'Password'}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              minLength={mode === 'register' ? 8 : undefined}
              required
            />
          </div>
          {mode === 'register' && (
            <p id="auth-password-hint" className="settings-hint" style={{ marginTop: '-8px', textAlign: 'left' }}>
              Must be at least 8 characters.
            </p>
          )}

          <button className="auth-btn" type="submit" disabled={loading}>
            {loading
              ? 'Please wait…'
              : mode === 'login'
                ? 'Log In'
                : 'Register'}
          </button>
        </form>

        {options.demo_enabled && (
          <button type="button" className="auth-demo-btn" onClick={handleDemo} disabled={loading}>
            Try Demo Mode
          </button>
        )}

        {options.registration_enabled && (
          <div className="auth-toggle">
            {mode === 'login' ? (
              <>
                Don&apos;t have an account?{' '}
                <button
                  type="button"
                  className="auth-toggle-btn"
                  onClick={() => {
                    setError('');
                    setMode('register');
                  }}
                >
                  Register
                </button>
              </>
            ) : (
              <>
                Already have an account?{' '}
                <button
                  type="button"
                  className="auth-toggle-btn"
                  onClick={() => {
                    setError('');
                    setMode('login');
                  }}
                >
                  Log In
                </button>
              </>
            )}
          </div>
        )}
      </div>
    </main>
  );
}
