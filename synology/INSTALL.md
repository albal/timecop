# Installing timecop on a Synology NAS (Container Manager)

## 1. Prepare each NAS being checked
On every NAS listed in `config.yaml`:
- Control Panel > User & Group: create user `timecop` with the password you put in `config.yaml`.
- Give it **Read only** access to the Time Machine shared folder (deny everything else).
- Control Panel > File Services > SMB > Advanced: minimum SMB protocol must be SMB2 or higher (default).

## 2. Put the files on the NAS that will run the container
1. The zip already contains your `config.yaml`. To change it first, edit it and rerun
   `./make-synology-bundle.sh`; or edit it on the NAS afterwards (passwords, Slack
   `webhook_url`, share names).
2. In File Station, open the `docker` shared folder (Container Manager creates it).
3. Upload `timecop-synology.zip` there.
4. Right-click the zip > **Extract** > **Extract here**. This creates `docker/timecop`
   containing everything, including an empty `data` folder.
5. Delete the zip (it contains your passwords).

## 3. Create the project
1. Container Manager > **Project** > **Create**.
2. Project name: `timecop`. Path: `/docker/timecop`.
3. Source: **Use existing docker-compose.yml**.
4. Skip the Web Station page, then **Done**. Container Manager builds the image (needs
   internet access to download the Python base image, takes a minute or two) and starts it.

## 4. Check it works
Container Manager > Container > `timecop` > **Log**. Within a minute you should see one
line per Mac, like:
```
INFO ds.office / TimeMachine / MacBook-Pro: last backup 2026-12-14 09:12 GMT (snapshot history)
```
`STATUS_LOGON_FAILURE` means the username or password is wrong; `cannot read share`
means the share name is wrong or the user has no access to it.

## Changing things later
- **config.yaml**: just edit it. The change is picked up at the next hourly check.
- **timecop.py** (new version): replace the file, then Project > `timecop` > **Action > Build**.
- To force an immediate check: Container > `timecop` > **Action > Restart**.
