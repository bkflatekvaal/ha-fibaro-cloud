# Troubleshooting

## Updates seem slow

Check that the device is selected and its state changes in Yubii. If live updates stop, Home Assistant checks the hub about once a minute and tries to reconnect automatically. Allow a full minute before checking again. You do not need to remove or re-add the integration.

## Sign-in and commands

- Expired sessions are renewed automatically using your saved login details. If Home Assistant asks you to sign in again, check both your cloud and local hub credentials and follow the reauthentication prompt.
- If a command fails, check the device's actual state before trying again. Commands are never resent automatically.
- For connection problems, check internet access and confirm you can access the hub in Fibaro / Yubii. Cloud service changes can also interrupt access.
- Additional verification such as MFA or CAPTCHA may require action in the vendor's interface and is not automated by this integration.

Protect your Home Assistant configuration and backups: they contain your saved login details.

[Back to setup](../README.md#setup)
