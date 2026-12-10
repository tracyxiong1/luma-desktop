//! Persistent workspace topology.
use crate::{profile_storage, workspaces::MAX_WORKSPACES};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, io, path::Path};

const VERSION: u32 = 1;
const MAX_BYTES: usize = 4096;
const MAX_NAMES_BYTES: usize = 8192;

pub(crate) fn valid_name(name: &str) -> bool {
    name.len() <= 256 && name.chars().count() <= 64 && !name.chars().any(char::is_control)
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DesktopNames {
    version: u32,
    pub(crate) names: BTreeMap<u64, String>,
}

impl DesktopNames {
    pub(crate) fn new(names: BTreeMap<u64, String>) -> Self {
        Self {
            version: VERSION,
            names,
        }
    }

    pub(crate) fn load(path: &Path) -> io::Result<Option<Self>> {
        let Some(names) = profile_storage::load::<Self>(path, MAX_NAMES_BYTES)? else {
            return Ok(None);
        };
        if names.version != VERSION
            || names.names.len() > MAX_WORKSPACES
            || names.names.iter().any(|(id, name)| {
                *id == 0 || name.is_empty() || name.trim() != name || !valid_name(name)
            })
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid desktop names",
            ));
        }
        Ok(Some(names))
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Layout {
    version: u32,
    pub(crate) ids: Vec<u64>,
    pub(crate) active: u64,
    pub(crate) next: u64,
}

impl Layout {
    pub(crate) fn new(ids: &[u64], active: u64, next: u64) -> Self {
        Self {
            version: VERSION,
            ids: ids.to_vec(),
            active,
            next,
        }
    }

    pub(crate) fn load(path: &Path) -> io::Result<Option<Self>> {
        let Some(layout) = profile_storage::load::<Self>(path, MAX_BYTES)? else {
            return Ok(None);
        };
        if layout.version != VERSION
            || layout.ids.is_empty()
            || layout.ids.len() > MAX_WORKSPACES
            || layout.ids[0] == 0
            || !layout.ids.windows(2).all(|pair| pair[0] < pair[1])
            || layout.next <= *layout.ids.last().unwrap()
            || !layout.ids.contains(&layout.active)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid workspace layout version or topology",
            ));
        }
        Ok(Some(layout))
    }
}
