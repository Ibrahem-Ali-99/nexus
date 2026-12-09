import { notFound } from "next/navigation";
import { SyntheticBanner } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { isSynthetic } from "@/lib/nav";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export default async function TenantLayout({
  children,
  params,
}: {
  children: React.ReactNode;
  params: Promise<{ tenant: string }>;
}) {
  const { tenant } = await params;
  if (!UUID.test(tenant)) notFound();
  const detail = await tryAdmin<{ name: string }>(`/admin/v1/tenants/${tenant}`);
  return (
    <>
      {detail.ok && isSynthetic(detail.data.name) ? <SyntheticBanner /> : null}
      {children}
    </>
  );
}
