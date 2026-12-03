import { AuthScreen } from "@/components/AuthOverlay";

type Props = {
  searchParams: Promise<{ next?: string; reason?: string }>;
};

export default async function SignUpPage({ searchParams }: Props) {
  const params = await searchParams;
  return (
    <AuthScreen view="signup" nextPath={params.next} reason={params.reason || ""} />
  );
}
