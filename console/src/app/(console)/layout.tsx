import Link from "next/link";
import { signOut, setTheme } from "@/app/actions";
import { Sidebar } from "@/components/sidebar";
import { TenantChrome } from "@/components/tenant-chrome";
import { requireSession } from "@/lib/admin";

export default async function ConsoleLayout({ children }: { children: React.ReactNode }) {
  const session = await requireSession();
  return (
    <div className="min-h-screen lg:grid lg:grid-cols-[232px_1fr]">
      <a href="#main" className="sr-only focus:not-sr-only focus:absolute focus:p-2">
        Skip to content
      </a>
      <aside className="border-b border-rule bg-sheet px-4 py-4 lg:sticky lg:top-0 lg:h-screen lg:overflow-y-auto lg:border-r lg:border-b-0">
        <Link href="/" className="mb-3 flex items-center gap-2 px-2 lg:mb-6" aria-label="NEXUS console home">
          <svg width="22" height="22" viewBox="0 0 28 28" fill="none" aria-hidden="true">
            <path d="M2 8h10l6 12h8" stroke="var(--signal)" strokeWidth="2.5" />
            <path d="M2 20h10l3-6" stroke="var(--graphite)" strokeWidth="2.5" />
            <circle cx="12" cy="8" r="2.5" fill="var(--signal)" />
          </svg>
          <span className="font-semibold tracking-tight">NEXUS</span>
        </Link>
        <TenantChrome session={session} slot="nav">
          {(tenant) => <Sidebar tenant={tenant} operator={session.role === "operator"} />}
        </TenantChrome>
      </aside>
      <div className="min-w-0">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-rule bg-sheet px-6 py-2.5">
          <TenantChrome session={session} slot="select" />
          <div className="flex items-center gap-3 text-sm">
            <span className="text-graphite">
              Signed in as <span className="font-medium text-ink">{session.role.replace("_", " ")}</span>
            </span>
            <form action={setTheme} className="flex items-center gap-1">
              <label htmlFor="theme" className="sr-only">
                Theme
              </label>
              <select id="theme" name="theme" defaultValue="" className="rounded-md border border-rule bg-sheet px-1.5 py-1">
                <option value="">System theme</option>
                <option value="light">Light</option>
                <option value="dark">Dark</option>
              </select>
              <button type="submit" className="rounded-md border border-rule px-2 py-1 hover:bg-signal-wash">
                Apply
              </button>
            </form>
            <form action={signOut}>
              <button type="submit" className="whitespace-nowrap rounded-md border border-rule px-2 py-1 hover:bg-signal-wash">
                Sign out
              </button>
            </form>
          </div>
        </div>
        <main id="main" className="mx-auto max-w-[1400px] px-6 py-6">
          {children}
        </main>
      </div>
    </div>
  );
}
