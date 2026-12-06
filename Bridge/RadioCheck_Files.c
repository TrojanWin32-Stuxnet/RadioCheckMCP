// Reads and lists files on the game's file systems (the base game, the engine and every loaded mod),
// for the game_read_file and game_list_files MCP tools. Nothing here writes: files are only opened with FileMode.READ.
// Paths are file system paths such as "scripts/Game/Components/Damage/SCR_CharacterDamageManagerComponent.c".
// A prefix like "$ArmaReforger:" picks one file system, e.g. the base game's copy of a file your mod overrides.
// Workbench drops any NET API reply over 512 KB (and then calls the handler "not existing"), so reads come in
// chunks and listings stop at a size budget. Searching from the root ("") scans every file in the game and can
// keep Workbench busy for a minute, so the MCP tool always asks for a folder.
// The first FindFiles call in a Workbench session shows a "Script Authorization Required" dialog,
// and Workbench doesn't answer anything until someone clicks Allow. Reading a file never asks.
// RadioCheck_ReadFiles reads many small files in one call, for indexing every script the game loads.
// Install: copy to <your mod>/Scripts/WorkbenchGame/RadioCheck/, then reload scripts.

class RadioCheck_ReadFileRequest : JsonApiStruct
{
	string path;
	int offset;
	int maxBytes;

	void RadioCheck_ReadFileRequest()
	{
		RegV("path");
		RegV("offset");
		RegV("maxBytes");
	}
}

class RadioCheck_ReadFileResponse : JsonApiStruct
{
	bool found;
	bool binary;
	int size;
	int nextOffset;
	string content;

	void RadioCheck_ReadFileResponse()
	{
		RegV("found");
		RegV("binary");
		RegV("size");
		RegV("nextOffset");
		RegV("content");
	}
}

class RadioCheck_ReadFile : NetApiHandler
{
	// Leaves room for JSON escaping (\r\n, \t, quotes) under the 512 KB reply limit
	static const int CHUNK_LIMIT = 200000;

	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_ReadFileRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_ReadFileRequest req = RadioCheck_ReadFileRequest.Cast(request);
		RadioCheck_ReadFileResponse response = new RadioCheck_ReadFileResponse();

		FileHandle file = FileIO.OpenFile(req.path, FileMode.READ);
		if (!file)
			return response;

		response.found = true;
		response.size = file.GetLength();
		response.nextOffset = req.offset;

		int length = response.size - req.offset;
		int chunk = req.maxBytes;
		if (chunk <= 0 || chunk > CHUNK_LIMIT)
			chunk = CHUNK_LIMIT;
		if (length > chunk)
			length = chunk;

		if (length > 0)
		{
			file.Seek(req.offset);
			int bytesRead = file.Read(response.content, length);
			if (response.content.Length() < bytesRead)
			{
				// A zero byte cut the text short: not a text file
				response.binary = true;
				response.content = string.Empty;
			}
			else if (req.offset + bytesRead < response.size)
			{
				// End a partial chunk on a line break, so the next one never starts inside a character.
				// Find the break with ToAscii and read again up to it: Substring stops at 8191 characters,
				// and seeking backwards in a packed file reads nothing, so the file is opened afresh.
				int cut = response.content.Length() - 1;
				while (cut >= 0 && response.content.ToAscii(cut) != 10)
				{
					cut--;
				}
				if (cut >= 0)
				{
					file.Close();
					file = FileIO.OpenFile(req.path, FileMode.READ);
					file.Seek(req.offset);
					file.Read(response.content, cut + 1);
				}
			}
			response.nextOffset = req.offset + response.content.Length();
		}

		file.Close();
		return response;
	}
}

class RadioCheck_FindFilesRequest : JsonApiStruct
{
	string path;
	string extension;
	string contains;
	int limit;
	int skip;	// matching entries to pass over, for paging through long listings

	void RadioCheck_FindFilesRequest()
	{
		RegV("path");
		RegV("extension");
		RegV("contains");
		RegV("limit");
		RegV("skip");
	}
}

class RadioCheck_FindFilesResponse : JsonApiStruct
{
	// Stays well under the 512 KB reply limit
	static const int BYTE_BUDGET = 300000;

	ref array<string> files = {};
	ref array<string> fileSystems = {};
	ref array<string> folders = {};
	int total;
	bool truncated;

	protected string m_sContains;
	protected int m_iLimit;
	protected int m_iSkip;
	protected int m_iSeen;
	protected int m_iBytes;

	void RadioCheck_FindFilesResponse()
	{
		RegV("files");
		RegV("fileSystems");
		RegV("folders");
		RegV("total");
		RegV("truncated");
	}

	void Setup(string contains, int limit, int skip)
	{
		m_sContains = contains;
		m_sContains.ToLower();
		m_iSkip = skip;
		m_iLimit = limit;
		if (m_iLimit <= 0)
			m_iLimit = 500;
	}

	// FindFiles callback. fileSystems[i] names where files[i] lives, e.g. "ArmaReforger" or a mod.
	void OnFileFound(string fileName, FileAttribute attributes = 0, string filesystem = string.Empty)
	{
		if (!m_sContains.IsEmpty())
		{
			string lower = fileName;
			lower.ToLower();
			if (!lower.Contains(m_sContains))
				return;
		}

		bool isFolder = (attributes & FileAttribute.DIRECTORY) != 0;
		if (!isFolder)
			total++;

		m_iSeen++;
		if (m_iSeen <= m_iSkip)
			return;

		if (files.Count() + folders.Count() >= m_iLimit || m_iBytes >= BYTE_BUDGET)
		{
			truncated = true;
			return;
		}
		m_iBytes += fileName.Length() + filesystem.Length() + 8;

		if (isFolder)
		{
			folders.Insert(fileName);
			return;
		}
		files.Insert(fileName);
		fileSystems.Insert(filesystem);
	}
}

class RadioCheck_FindFiles : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_FindFilesRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_FindFilesRequest req = RadioCheck_FindFilesRequest.Cast(request);
		RadioCheck_FindFilesResponse response = new RadioCheck_FindFilesResponse();
		response.Setup(req.contains, req.limit, req.skip);
		FileIO.FindFiles(response.OnFileFound, req.path, req.extension);
		return response;
	}
}

class RadioCheck_ReadFilesRequest : JsonApiStruct
{
	ref array<string> paths = {};
	int maxBytes;	// total for the whole reply

	void RadioCheck_ReadFilesRequest()
	{
		RegV("paths");
		RegV("maxBytes");
	}
}

class RadioCheck_ReadFilesResponse : JsonApiStruct
{
	ref array<string> contents = {};	// one per handled path, in order
	ref array<int> tooLarge = {};	// indexes of files bigger than maxBytes on their own; read those with RadioCheck_ReadFile
	ref array<int> missing = {};
	int read;	// how many paths were handled; send the rest again

	void RadioCheck_ReadFilesResponse()
	{
		RegV("contents");
		RegV("tooLarge");
		RegV("missing");
		RegV("read");
	}
}

class RadioCheck_ReadFiles : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_ReadFilesRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_ReadFilesRequest req = RadioCheck_ReadFilesRequest.Cast(request);
		RadioCheck_ReadFilesResponse response = new RadioCheck_ReadFilesResponse();

		int budget = req.maxBytes;
		if (budget <= 0 || budget > RadioCheck_ReadFile.CHUNK_LIMIT)
			budget = RadioCheck_ReadFile.CHUNK_LIMIT;

		int used;
		int size;
		string content;
		FileHandle file;
		for (int i = 0, count = req.paths.Count(); i < count; i++)
		{
			file = FileIO.OpenFile(req.paths[i], FileMode.READ);
			if (!file)
			{
				response.missing.Insert(i);
				response.contents.Insert(string.Empty);
				response.read++;
				continue;
			}

			size = file.GetLength();
			if (size > budget)
			{
				file.Close();
				response.tooLarge.Insert(i);
				response.contents.Insert(string.Empty);
				response.read++;
				continue;
			}

			if (used + size > budget)
			{
				file.Close();
				break;
			}

			content = string.Empty;
			file.Read(content, size);
			file.Close();
			response.contents.Insert(content);
			used += size;
			response.read++;
		}

		return response;
	}
}
