import { Component, type ErrorInfo, type ReactNode } from 'react';
import { isChunkLoadError, reloadOnceForNewBuild } from '../utils/chunkReload';
import './ErrorBoundary.css';

interface Props {
  children: ReactNode;
  /** When this value changes (e.g. the route), a shown error is cleared. */
  resetKey?: string;
  /** Full-page layout for the top-level boundary. */
  fullPage?: boolean;
}

interface State {
  error: Error | null;
  resetKey?: string;
}

export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, resetKey: this.props.resetKey };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    if (props.resetKey !== state.resetKey) {
      return { error: null, resetKey: props.resetKey };
    }
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    if (isChunkLoadError(error) && reloadOnceForNewBuild()) return;
    console.error('Page crashed', error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const stale = isChunkLoadError(error);
    return (
      <div className={`error-boundary ${this.props.fullPage ? 'error-boundary-full' : ''}`} role="alert">
        <div className="error-boundary-card">
          <h2>{stale ? 'A new version is available' : 'Something went wrong on this page'}</h2>
          <p>
            {stale
              ? 'The app was updated while this tab was open. Reload to continue.'
              : 'Reload to try again. If it keeps happening, tell the system admin what you were doing.'}
          </p>
          <div className="error-boundary-actions">
            <button type="button" className="btn-primary" onClick={() => window.location.reload()}>
              Reload
            </button>
            {!stale && !this.props.fullPage && (
              <button type="button" className="btn-secondary" onClick={() => this.setState({ error: null })}>
                Try again
              </button>
            )}
          </div>
          {!stale && <code className="error-boundary-detail">{error.message}</code>}
        </div>
      </div>
    );
  }
}
