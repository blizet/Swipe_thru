import type { Metadata } from "next";
import { LegalPage, type LegalSection } from "@/components/legal/LegalPage";

export const metadata: Metadata = {
  title: "Terms of Service | Conduence",
  description: "The terms for using Conduence market research, AI agents, and optional trading features.",
};

const SECTIONS: LegalSection[] = [
  {
    id: "agreement-and-service",
    title: "Agreement and service",
    body: (
      <p>
        By accessing or using Conduence websites, apps, and related services (the “Service”),
        you agree to these Terms of Service (“Terms”). The Service provides market information,
        research tools, AI features, configurable agents, and, where available, tools that can
        submit trading instructions to third-party venues. If you do not agree, do not use the Service.
      </p>
    ),
  },
  {
    id: "eligibility-and-accounts",
    title: "Eligibility and accounts",
    body: (
      <p>
        You must be at least 18 and legally able to use the Service and any connected trading
        venue in your location. You are responsible for accurate account information, keeping
        credentials secure, and activity under your account. Tell us promptly if you suspect
        unauthorized access. You may not use the Service where its use or a connected venue
        is prohibited by applicable law or venue rules.
      </p>
    ),
  },
  {
    id: "research-and-ai-output",
    title: "Research and AI output",
    body: (
      <p>
        Market data, analysis, model output, and agent suggestions may be incomplete, delayed,
        or wrong. They are provided for information and are not personalized investment,
        financial, legal, or tax advice. You are responsible for reviewing outputs and making
        your own decisions. No result, forecast, or return is guaranteed.
      </p>
    ),
  },
  {
    id: "agents-wallets-and-trading-risk",
    title: "Agents, wallets, and trading risk",
    body: (
      <>
        <p>
          If you enable live trading, an agent may act on your configuration and submit orders
          without asking you to approve each order. You are responsible for the agent settings,
          limits, wallet funding, and permissions you choose. Trading can cause partial or total
          loss of funds. Orders, market settlement, transfers, and blockchain transactions may
          be delayed, fail, or be irreversible. You should understand the risks and the connected
          venue’s rules before enabling live activity.
        </p>
        <p>
          The Service may interact with wallet, signing, blockchain, and market providers.
          Their availability and rules are outside our control. Conduence does not guarantee
          order execution, liquidity, market availability, or the ability to reverse a transaction.
        </p>
      </>
    ),
  },
  {
    id: "your-content-and-instructions",
    title: "Your content and instructions",
    body: (
      <p>
        You retain rights in content you provide. You grant Conduence and its service providers
        permission to host, process, transmit, and display that content as needed to provide,
        secure, and support the Service. You are responsible for ensuring that your content and
        instructions are lawful and that you have the right to provide them. Do not submit
        information you are not authorized to share.
      </p>
    ),
  },
  {
    id: "fees-and-credits",
    title: "Fees and credits",
    body: (
      <p>
        Some features use prepaid Conduence credits. Prices, minimum purchases, and usage
        rates are shown in the Service or at checkout. Your balance can decrease as features
        run, including automated agents. We may pause a feature when available credits fall
        below a required threshold. Credits pay for Service usage; they are separate from funds
        in a trading wallet. Payment processing is handled by a third-party provider. Any
        refund or payment dispute will be handled under applicable law and the terms shown
        at purchase.
      </p>
    ),
  },
  {
    id: "acceptable-use",
    title: "Acceptable use",
    body: (
      <>
        <p>You may not:</p>
        <ul>
          <li>Use the Service for unlawful activity, market manipulation, fraud, or violations of a connected venue’s rules.</li>
          <li>Interfere with security or operation, probe for vulnerabilities without permission, or access another person’s account or data.</li>
          <li>Misrepresent your identity or rights, or upload malicious code or content that infringes others’ rights.</li>
          <li>Resell or exploit the Service in a way that harms its users or infrastructure without our permission.</li>
        </ul>
      </>
    ),
  },
  {
    id: "third-party-services",
    title: "Third-party services",
    body: (
      <p>
        Google sign-in, payment, wallet, messaging, data, and trading features may depend on
        third-party services. Your use of those services may also be subject to their terms
        and policies. We are not responsible for their independent actions, outages, or changes.
        See our <a href="/privacy-policy">Privacy Policy</a> for information about data sharing.
      </p>
    ),
  },
  {
    id: "service-changes-and-account-closure",
    title: "Service changes and account closure",
    body: (
      <p>
        We may change, suspend, or discontinue features, including to address security,
        legal, or provider issues. We may restrict or close an account that violates these
        Terms or creates risk for the Service or others. You may stop using the Service at
        any time and request account deletion by contacting us. Ending use does not undo
        completed trades, public blockchain records, or payment obligations already incurred.
      </p>
    ),
  },
  {
    id: "disclaimers-and-liability",
    title: "Disclaimers and liability",
    body: (
      <p>
        To the extent permitted by law, the Service is provided “as is” and “as available,”
        without warranties of uninterrupted operation, accuracy, fitness for a particular
        purpose, or trading results. To the extent permitted by law, Conduence is not liable
        for indirect, incidental, special, or consequential losses, including lost profits,
        market losses, or lost data. Nothing in these Terms limits liability that cannot
        legally be limited or your rights under mandatory consumer law.
      </p>
    ),
  },
  {
    id: "changes-and-contact",
    title: "Changes and contact",
    body: (
      <p>
        We may revise these Terms. We will post a new version with an updated date and give
        additional notice where required. Your continued use after changes take effect means
        you accept the revised Terms. For questions, account requests, or disputes, contact{" "}
        <a href="mailto:contact@conduence.xyz">contact@conduence.xyz</a>.
      </p>
    ),
  },
];

export default function TermsOfServicePage() {
  return (
    <LegalPage
      doc="terms"
      title="Terms of Service"
      summary="These terms describe your responsibilities and the risks of using Conduence, including AI research and optional automated trading."
      sections={SECTIONS}
    />
  );
}
