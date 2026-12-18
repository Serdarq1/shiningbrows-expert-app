# Velora rewards activation

The native Home and Profile screens read the signed-in expert’s balance on focus and when returning to the foreground. The admin can also see balances in Experts → expert detail. Guest sessions and other roles, including master, cannot view another expert’s balance.

## Configure the servers

1. In the **Velora database**, apply `apps/api/sql/2026-12-18_shining_rewards.sql` from the Velora Dashboard repository. Confirm the exact Shining Brows salon UUID with the account owner.
2. Generate a dedicated random integration token with `openssl rand -hex 32`. Store the same value as `SHINING_REWARDS_TOKEN` in both servers’ secret stores. Keep all credentials out of Expo, source control and screenshots.
3. Configure `SHINING_REWARDS_SALON_ID` on the Velora API only. Use the confirmed salon UUID. Deploy the Velora API including the integration router. It uses Velora’s existing Supabase credentials.
4. In the **Expert database**, apply [the Expert migration](supabase/migrations/20261218000001_private_rewards.sql). The Expert server needs its own Supabase service role key in `SUPABASE_SERVICE_KEY`, a unique strong Flask `SECRET_KEY` and `VELORA_API_URL` set to the HTTPS base URL of the Velora API. Deploy the Expert backend with the updated requirements.
5. Use a known test expert to compare the Home, Profile and admin detail balances with Velora. Check that another signed-in expert gets HTTP 403 on the test expert’s rewards route. Release the updated mobile app after these checks.

## Matching and corrections

Each lookup checks the stored contacts. Email matching trims spaces and ignores case. Turkish phone formats normalize to +90. Other countries need an international prefix. Duplicates or conflicting matches hide the balance. A unique email match links automatically. A phone-only match requires an admin to open that expert in the directory, tap **Velora eşleşmesini doğrula**, check the displayed client against Velora, and confirm only after verifying ownership.

Velora remains the source of the balance. The private Expert table stores links, never points. A different Velora client cannot silently replace an existing link. For incorrect links, first correct the contacts in both systems and verify ownership. Then a database administrator can remove the affected row from `expert_reward_links` so the next lookup repeats matching.

An unavailable integration or missing match hides the row. A true zero displays as zero. To disable the integration, remove the shared token on Velora and restart that service.
