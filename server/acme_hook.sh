#!/bin/bash
echo "$CERTBOT_VALIDATION" > /tmp/acme_txt.txt
echo "$CERTBOT_DOMAIN" >> /tmp/acme_txt.txt
sleep 300
