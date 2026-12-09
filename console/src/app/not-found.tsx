import Link from "next/link";

export default function NotFound() {
  return (
    <main id="main" className="mx-auto max-w-xl px-6 py-16">
      <h1 className="text-xl font-semibold">Page not found</h1>
      <p className="mt-2 text-graphite">There is no console page at this address.</p>
      <Link href="/" className="mt-4 inline-block text-signal underline-offset-2 hover:underline">
        Go to the console home
      </Link>
    </main>
  );
}
