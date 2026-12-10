import { cookies } from "next/headers";
import Link from "next/link";
import { signOut } from "@/app/actions";
import { DemoWorkspaceIndicator, type DemoWorkspaceVariant } from "@/components/demo-workspace";
import { Icon, Logo } from "@/components/icons";
import { Sidebar } from "@/components/sidebar";
import { activeTenant, TenantChrome } from "@/components/tenant-chrome";
import { ThemeSwitch, type ThemeChoice } from "@/components/theme-switch";
import { requireSession, tryAdmin } from "@/lib/admin";
import { isSynthetic } from "@/lib/nav";
import type { Session } from "@/lib/session";

const ROLE: Record<string, string> = { operator: "Operator", tenant_admin: "Tenant admin", viewer: "Viewer" };

async function demoWorkspace(session: Session): Promise<{ variant: DemoWorkspaceVariant; snapshotDate?: string } | null> {
  if (session.kind === "showcase") {
    const snapshotDate = process.env.SHOWCASE_CAPTURED_DATE;
    return { variant: "showcase", snapshotDate: snapshotDate || undefined };
  }
  if (session.kind === "public_demo") return { variant: "hosted-viewer" };
  const tenantId = (await activeTenant()) ?? session.tenantId;
  if (!tenantId) return null;
  const detail = await tryAdmin<{ name: string }>(`/admin/v1/tenants/${tenantId}`, session);
  if (detail.ok && isSynthetic(detail.data.name)) return { variant: "hosted" };
  return null;
}

export default async function ConsoleLayout({ children }: { children: React.ReactNode }) {
  const session = await requireSession();
  const workspace = await demoWorkspace(session);
  const stamp = (await cookies()).get("nx_theme")?.value;
  const theme: ThemeChoice =
    stamp === "light" || stamp === "dark" || stamp === "system" ? stamp : "dark";
  const sessionLabel = session.kind === "public_demo" || session.kind === "showcase";
  return (
    <div className="min-h-screen lg:grid lg:grid-cols-[244px_1fr] lg:bg-[linear-gradient(to_right,var(--sheet)_244px,transparent_244px)]">
      <a
        href="#main"
        className="sr-only z-50 rounded-md bg-sheet px-3 py-2 shadow-pop focus:not-sr-only focus:absolute focus:top-2 focus:left-2"
      >
        Skip to content
      </a>
      <aside className="border-b border-rule bg-sheet px-3 py-3 lg:sticky lg:top-0 lg:flex lg:h-screen lg:flex-col lg:overflow-y-auto lg:border-r lg:border-b-0 lg:px-3 lg:py-4">
        <Link href="/" className="mb-3 flex items-center gap-2.5 rounded-md px-2.5 py-1 lg:mb-6" aria-label="NEXUS console home">
          <Logo size={26} />
          <span className="flex flex-col leading-none">
            <span className="text-[15px] font-semibold tracking-[0.08em]">NEXUS</span>
            <span className="mt-1 text-2xs text-faint">Gateway console</span>
          </span>
        </Link>
        <TenantChrome session={session} slot="nav">
          {(tenant) => <Sidebar tenant={tenant} operator={session.role === "operator"} />}
        </TenantChrome>
        <p className="mt-auto hidden px-2.5 pt-6 text-2xs leading-relaxed text-faint lg:block">
          Self-hosted. Admin calls stay on the gateway&apos;s loopback.
        </p>
      </aside>
      <div className="min-w-0">
        <header className="sticky top-0 z-30 flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-rule bg-sheet/90 px-4 py-2 backdrop-blur-sm sm:px-6">
          <TenantChrome session={session} slot="select" />
          <div className="flex items-center gap-2 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              {workspace ? <DemoWorkspaceIndicator variant={workspace.variant} snapshotDate={workspace.snapshotDate} /> : null}
              {!sessionLabel ? (
                <span className="hidden items-center gap-2 rounded-md border border-rule px-2 py-1 text-2xs text-graphite sm:flex">
                  <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-pass" />
                  Signed in as <span className="font-medium text-ink">{ROLE[session.role] ?? session.role}</span>
                </span>
              ) : null}
            </div>
            <ThemeSwitch initial={theme} />
            <form action={signOut}>
              <button
                type="submit"
                className="flex items-center gap-1.5 whitespace-nowrap rounded-md border border-rule px-2.5 py-1 text-sm text-graphite hover:border-rule-strong hover:text-ink"
              >
                <Icon name="signout" size={14} />
                Sign out
              </button>
            </form>
          </div>
        </header>
        <main id="main" className="mx-auto max-w-[1440px] px-4 py-6 sm:px-6 lg:px-8 lg:py-7">
          {children}
        </main>
      </div>
    </div>
  );
}
