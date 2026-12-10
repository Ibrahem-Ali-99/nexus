"use client";

// Static showcase: there is no sign-in and no session to start or end.
export type SignInState = { error: string | null };
export async function signIn(): Promise<SignInState> {
  return { error: "This preview opens directly into the demo workspace." };
}
export async function startDemo(): Promise<SignInState> {
  return { error: "This preview opens directly into the demo workspace." };
}
export async function signOut(): Promise<void> {}
