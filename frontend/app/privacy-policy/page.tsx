import type { Metadata } from "next";
import { LegalPage, type LegalSection } from "@/components/legal/LegalPage";

export const metadata: Metadata = {
  title: "Privacy Policy | Conduence",
  description: "How Conduence collects, uses, and shares information when you use its market research and agent platform.",
};

const SECTIONS: LegalSection[] = [
  {
    id: "who-this-policy-covers",
    title: "Who this policy covers",
    body: (
      <p>
        This policy applies to Conduence websites, apps, and related services (the “Service”).
        Conduence is the party responsible for the information described here. If you have a
        privacy question or request, email <a href="mailto:contact@conduence.xyz">contact@conduence.xyz</a>.
      </p>
    ),
  },
  {
    id: "information-we-collect",
    title: "Information we collect",
    body: (
      <ul>
        <li><strong>Account information:</strong> your email address, name, account identifier, authentication details, and profile preferences.</li>
        <li><strong>Content you provide:</strong> chats, prompts, uploaded or entered research material, memory graphs, agent instructions, settings, and feedback.</li>
        <li><strong>Trading information:</strong> wallet addresses and identifiers, agent configurations, orders, positions, transaction history, and related activity when you use trading features.</li>
        <li><strong>Payment and usage information:</strong> checkout and payment status, purchased credits, usage records, and billing history. Payment card details are handled by the payment provider rather than entered into Conduence.</li>
        <li><strong>Technical information:</strong> device and browser details, IP address, diagnostic logs, and information needed to maintain a session, prevent abuse, and operate the Service.</li>
        <li><strong>Optional connections:</strong> identifiers and information needed to link services you choose to connect, such as a Telegram chat.</li>
      </ul>
    ),
  },
  {
    id: "google-sign-in",
    title: "Google sign-in",
    body: (
      <p>
        If you sign in with Google, Google and our authentication provider give us the basic
        identity information needed to create and secure your account, such as your name,
        email address, and account identifier. We use that information for sign-in, account
        management, and support. The current Google sign-in flow does not request access to
        your Gmail messages, Google Drive files, or Google Calendar data.
      </p>
    ),
  },
  {
    id: "how-we-use-information",
    title: "How we use information",
    body: (
      <>
        <p>We use information to:</p>
        <ul>
          <li>Provide accounts, market research, chats, memory, agents, and requested trading features.</li>
          <li>Process instructions, run AI features, maintain agent state, and show relevant history and results.</li>
          <li>Process payments, measure usage, apply credits, and provide billing support.</li>
          <li>Secure the Service, investigate errors or misuse, and communicate service or policy updates.</li>
          <li>Meet legal obligations and respond to valid legal requests.</li>
        </ul>
      </>
    ),
  },
  {
    id: "legal-bases-where-applicable",
    title: "Legal bases where applicable",
    body: (
      <p>
        Where a law requires a legal basis, we process information to perform our agreement
        with you, meet legal obligations, and pursue legitimate interests such as securing
        and improving the Service. We rely on consent where required for an optional use;
        you can withdraw that consent, although doing so may stop the related feature.
      </p>
    ),
  },
  {
    id: "when-information-is-shared",
    title: "When information is shared",
    body: (
      <>
        <p>
          We share information with providers only as needed to deliver the feature you use.
          This includes Supabase for authentication and data storage; AI model and memory
          providers, including Zep, to process conversations and agent context; Stripe for
          checkout; Privy for wallet and signing services; and Polymarket or other market
          infrastructure when a trade is submitted. If you link Telegram, information needed
          for that connection is exchanged with Telegram. Hosting, security, and operational
          providers may also process technical data on our behalf.
        </p>
        <p>
          We may disclose information if required by law, to protect users or the Service,
          or as part of a business transfer. Transactions submitted to a blockchain or a
          public market may be publicly visible and cannot generally be deleted by Conduence.
          Third-party services have their own privacy practices.
        </p>
      </>
    ),
  },
  {
    id: "browser-storage",
    title: "Browser storage",
    body: (
      <p>
        The Service uses browser storage and similar technologies to keep you signed in,
        remember preferences, and cache app data for faster use. Some information can remain
        on your device until you sign out, clear browser data, or remove it through the app.
        Your browser settings can control cookies and local storage, though blocking essential
        storage may prevent sign-in or other features from working.
      </p>
    ),
  },
  {
    id: "retention-and-security",
    title: "Retention and security",
    body: (
      <p>
        We retain account and content data while your account is active and as needed to
        provide the Service. After a deletion request, we may keep limited records for
        security, dispute resolution, accounting, or legal obligations. Retention also
        depends on the type of record, whether an agent or transaction remains active,
        provider backup cycles, and applicable law. Public blockchain records are outside
        our control. We use technical and organizational safeguards, but no online service
        can guarantee absolute security.
      </p>
    ),
  },
  {
    id: "your-choices-and-rights",
    title: "Your choices and rights",
    body: (
      <p>
        You can choose whether to use optional integrations and trading features, and you
        can unlink supported connections in the app. You may request access to, correction
        of, or deletion of your personal information by emailing{" "}
        <a href="mailto:contact@conduence.xyz">contact@conduence.xyz</a>. Depending on where
        you live, you may also have rights to receive a copy of your data, object to or
        restrict certain processing, withdraw consent where processing relies on consent,
        or complain to a privacy authority. We may need to verify your identity before
        fulfilling a request, and some exceptions may apply under law.
      </p>
    ),
  },
  {
    id: "automated-agent-decisions",
    title: "Automated agent decisions",
    body: (
      <p>
        If you turn on a live agent, it may combine your instructions and settings with
        market data and AI output to decide whether to submit an order. Its actions can
        affect your wallet and may cause financial loss. You can review and change agent
        settings or pause an agent in the Service. Contact us if you need information about
        a particular decision or want to exercise a right available under your local law.
      </p>
    ),
  },
  {
    id: "international-processing-and-children",
    title: "International processing and children",
    body: (
      <p>
        Our providers may process information in countries other than yours. Where required,
        we take the steps required by applicable law for international transfers. The Service is not
        intended for children under 18. If you believe a child has provided us personal
        information, contact us so we can review and address it.
      </p>
    ),
  },
  {
    id: "changes-to-this-policy",
    title: "Changes to this policy",
    body: (
      <p>
        We may update this policy as the Service or our data practices change. We will post
        the updated version here with a new date and provide additional notice when required
        by law. Questions can be sent to <a href="mailto:contact@conduence.xyz">contact@conduence.xyz</a>.
      </p>
    ),
  },
];

export default function PrivacyPolicyPage() {
  return (
    <LegalPage
      doc="privacy"
      title="Privacy Policy"
      summary="This policy explains what information Conduence handles when you visit the site, sign in, research markets, or use agents and trading features."
      sections={SECTIONS}
    />
  );
}
