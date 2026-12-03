"use client";

import { useEffect } from "react";
import { createPortal } from "react-dom";
import { ArrowRight, Bell, Gift, Shield, Sparkles, X } from "lucide-react";
import { useAuth } from "@/lib/auth";

function grantLabel(cp: number | undefined): string | null {
  if (!cp || cp <= 0) return null;
  return `${cp.toLocaleString()} CP`;
}

function features(grant: string | null) {
  return [
    { icon: Sparkles, label: "Shape your thesis" },
    { icon: Shield, label: "Agent on your rules" },
    {
      icon: Gift,
      label: grant ? `Start with ${grant} of free usage` : "Start with free usage",
    },
    { icon: Bell, label: "Get updates for the triggers that you create" },
  ];
}

function FeatureLabel({ label, amount }: { label: string; amount: string | null }) {
  const index = amount ? label.indexOf(amount) : -1;
  if (!amount || index === -1) return label;
  return (
    <>
      {label.slice(0, index)}
      <strong className="guest-trial-modal__amount">{amount}</strong>
      {label.slice(index + amount.length)}
    </>
  );
}

export function GuestTrialModal({
  title,
  onClose,
  onStart,
  onSignIn,
}: {
  /** Why the modal opened (e.g. a Shape send); replaces the default title. */
  title?: string;
  onClose: () => void;
  onStart: () => void;
  onSignIn: () => void;
}) {
  const { config } = useAuth();
  const grant = grantLabel(config?.billing?.onboarding_cp);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return createPortal(
    <div
      className="guest-trial-modal"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="guest-trial-modal__card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="guest-trial-title"
      >
        <button
          type="button"
          className="guest-trial-modal__close"
          aria-label="Close"
          onClick={onClose}
        >
          <X size={16} strokeWidth={2.2} aria-hidden="true" />
        </button>

        <h2 id="guest-trial-title" className="guest-trial-modal__title">
          {title || "Work while you sleep"}
        </h2>
        <p className="guest-trial-modal__subtitle">
          A second brain that remembers your thesis and keeps working while you
          sleep.
        </p>

        <div className="guest-trial-modal__access">
          <p className="guest-trial-modal__access-label">What you get</p>
          <ul className="guest-trial-modal__access-list">
            {features(grant).map((feature) => {
              const Icon = feature.icon;
              return (
                <li key={feature.label}>
                  <Icon size={18} strokeWidth={1.75} aria-hidden="true" />
                  <span>
                    <FeatureLabel label={feature.label} amount={grant} />
                  </span>
                </li>
              );
            })}
          </ul>
        </div>

        <button
          type="button"
          className="guest-trial-modal__cta"
          onClick={onStart}
        >
          {grant ? `Get ${grant} for free` : "Start free"}
          <ArrowRight size={16} strokeWidth={2.2} aria-hidden="true" />
        </button>
        <p className="guest-trial-modal__fine">No card required</p>
        <p className="guest-trial-modal__signin">
          Already have an account?{" "}
          <button type="button" onClick={onSignIn}>
            Sign in
          </button>
        </p>
      </div>
    </div>,
    document.body,
  );
}
