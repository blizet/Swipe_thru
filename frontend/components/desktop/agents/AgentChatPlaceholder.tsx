"use client";

/**
 * The agent page's chat box, with nothing behind it.
 *
 * This used to be `<ChatApp surface="agents">`, which carried an entire second
 * personality through that component — a send path, history hydration, an agent
 * picker, and instruction-graph selection — for a box the user cannot type in.
 * The feature it talked to is gone, so what remains is presentation: the same
 * markup and class names, no state, no hooks, no network.
 *
 * Keep it purely presentational. If this box ever does something again, it
 * should get its own wiring rather than a `surface` flag threaded back through
 * the shared chat component.
 */
export function AgentChatPlaceholder() {
  return (
    <>
      <main className="log" id="log" aria-live="polite">
        <div className="log__empty">
          Start a conversation to see your chat here.
        </div>
      </main>

      <div className="composer-wrap">
        <div className="w-full">
          <form
            className="composer composer--agents pointer-events-none opacity-60"
            data-disabled="true"
            onSubmit={(event) => event.preventDefault()}
            style={{
              borderRadius: "16px",
              background: "#FFFFFF",
              backgroundColor: "#FFFFFF",
              borderColor: "rgba(11, 11, 12, 0.12)",
              boxShadow: "none",
              backdropFilter: "none",
              WebkitBackdropFilter: "none",
            }}
          >
            <textarea
              id="input"
              className="composer__input"
              placeholder="Agent instructions : Coming soon!!!!!"
              rows={1}
              disabled
              value=""
              readOnly
            />
            <div className="composer__bar">
              <div className="composer__actions">
                <button
                  type="button"
                  className="orb-btn"
                  aria-label="Connect voice agent"
                  title="Voice agent"
                  disabled
                >
                  <svg
                    className="orb-icon orb-icon--wave"
                    viewBox="0 0 24 24"
                    width="16"
                    height="16"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.2"
                    strokeLinecap="square"
                    strokeLinejoin="miter"
                    aria-hidden="true"
                  >
                    <line x1="4" y1="9" x2="4" y2="15" />
                    <line x1="9" y1="6" x2="9" y2="18" />
                    <line x1="15" y1="4" x2="15" y2="20" />
                    <line x1="20" y1="8" x2="20" y2="16" />
                  </svg>
                </button>
                <button
                  type="submit"
                  className="sq-btn sq-btn--send"
                  aria-label="Send"
                  disabled
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="16"
                    height="16"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.3"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <line x1="22" y1="2" x2="11" y2="13" />
                    <polygon points="22 2 15 22 11 13 2 9 22 2" />
                  </svg>
                </button>
              </div>
            </div>
          </form>
        </div>
      </div>
    </>
  );
}
