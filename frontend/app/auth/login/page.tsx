import { AuthScreen } from "@/components/AuthOverlay";

type Props = {
  searchParams: Promise<{ next?: string; reason?: string }>;
};

export default async function LoginPage({ searchParams }: Props) {
  const params = await searchParams;
  return (
    <AuthScreen view="signin" nextPath={params.next} reason={params.reason || ""} />
  );
}
